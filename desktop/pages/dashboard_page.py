"""desktop/pages/dashboard_page.py -- Dashboard page (Qt).

Replaces the Streamlit ``page_dashboard()`` with a native Qt page that:
  - Shows charts in a scrollable grid
  - Supports KPI cards
  - Provides HTML export via the headless export service
  - Handles saved-session viewing
"""

from __future__ import annotations
from desktop.widgets import block_signals

import copy
import json
import logging
import math
import re
import time
import uuid
from pathlib import Path
from services.board_history import BoardHistory, capture_board_snapshot, is_geometry_only_delta
from typing import Any, Optional

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QMovie, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QGridLayout, QLineEdit, QComboBox, QFileDialog,
    QMessageBox, QFrame, QSplitter, QTextEdit, QCheckBox, QSpinBox,
    QColorDialog, QFontComboBox, QInputDialog,
    QDialog, QDialogButtonBox, QToolButton, QButtonGroup, QMenu,
    QSizePolicy, QToolTip,
)

from desktop import theme as _theme_mod
from desktop.theme import PAGE_MARGINS
from desktop.session_bridge import SessionBridge
from desktop.widgets.kpi_dialog import KpiDialog
from desktop.widgets.formatting_pane import (
    CollapsibleSection, FieldRow, PresetGallery,
)
from desktop.widgets.icon_registry import get_icon, make_icon_title
from desktop.widgets.report_canvas import ReportCanvas
from desktop.widgets import tile_geometry
from modules.canvas_geometry import TITLE_UID as _TITLE_UID
from modules.canvas_geometry import SLICER_DEFAULT_W
# Key stored alongside the tile geometry to record that the board was saved on
# the FREE canvas, so the grid migration never re-reads a free arrangement as
# legacy cells. Its value is a bare string; every geometry consumer filters by
# isinstance(dict), so it is ignored everywhere it is not explicitly read here.
_MODE_KEY = "__ly_mode__"
_FREE_MODE = "free-v2"
_FREE_MODES = {"free", _FREE_MODE}
from desktop.workers import ExportWorker, ReportPreviewWorker
from services.export_service import (
    build_export_report, build_export_charts, apply_preset, EXPORT_PRESETS,
    EXPORT_DEFAULTS, export_defaults_for,
)
from services.database_service import (
    save_session_db, update_session_db, get_session_charts,
    get_session_meta, clear_draft, invalidate_sessions_cache,
)

log = logging.getLogger(__name__)

# The page widths the exporter understands, read from the service so the panel
# cannot offer a width the report writer does not handle. The panel used to
# hard-code ["Auto", "Fixed"], which made Narrow and Wide unreachable.
_EXPORT_WIDTHS = ("Auto", "Narrow", "Wide", "Full")

# Live-preview regeneration debounce, in ms. A combo box or a colour swatch
# changes once, so it gets the short delay; a spin box or a dragged slider
# streams values and must not rebuild the report per intermediate value.
_REGEN_FAST_MS = 220
_REGEN_SLOW_MS = 450

# Grid geometry lives in grid units, never pixels, so a window resize or a
# column-count change preserves the arrangement the user built.
MIN_TILE_SPAN = 1


def _df_is_empty(df) -> bool:
    """Perform df is empty."""
    if df is None:
        return True
    if hasattr(df, "is_empty"):
        return bool(df.is_empty())
    if hasattr(df, "empty"):
        return bool(df.empty)
    return len(df) == 0


# Default values for every export-style key. Imported from the export service
# rather than restated here: the panel, the live-apply path, the preview and the
# exported payload must all agree on the same defaults, and two hand-maintained
# copies of one 23-key dict is how they silently drifted apart before.
class _ThemeAwareDefaults(dict):
    """EXPORT_DEFAULTS that follow the app theme, lazily.

    The board was built from one hard-coded dark palette, so in light mode it
    stayed permanently dark ("permanent dark canvas" report, 2026-11-24).
    Unstyled keys now resolve against the CURRENT app theme: light mode gets
    the light export palette, dark mode the historical dark one. A key the
    user set explicitly is stored on the bridge and always wins over these
    defaults (``bridge.get(key, _STYLE_DEFAULTS[key])`` everywhere), so this
    only changes what a never-touched board looks like.
    """

    def _src(self):
        """Perform src."""
        try:
            from desktop.theme import current_mode
            return export_defaults_for(current_mode())
        except Exception:
            return dict(EXPORT_DEFAULTS)

    def __getitem__(self, key):
        """Implement Python `getitem` behavior."""
        return self._src()[key]

    def get(self, key, default=None):
        """Return the widget."""
        return self._src().get(key, default)

    def items(self):
        """Perform items."""
        return self._src().items()

    def keys(self):
        """Perform keys."""
        return self._src().keys()

    def values(self):
        """Perform values."""
        return self._src().values()

    def __iter__(self):
        """Implement Python `iter` behavior."""
        return iter(self._src())

    def __len__(self):
        """Implement Python `len` behavior."""
        return len(self._src())

    def __contains__(self, key):
        """Implement Python `contains` behavior."""
        return key in self._src()

    def copy(self):
        """Copy the widget."""
        return self._src()

    def __repr__(self):
        """Implement Python `repr` behavior."""
        return repr(self._src())


_STYLE_DEFAULTS = _ThemeAwareDefaults()

# Appearance-only controls with a DOM patch do not need to regenerate and
# reload the report document. Layout and board-content changes still use the
# background render pipeline.
_LIVE_STYLE_KEYS = frozenset({
    "ex_bg", "ex_bg_image", "ex_bg_image_opacity", "ex_bg_blend",
    "ex_card", "ex_kpi", "ex_accent", "ex_border", "ex_text",
    "ex_not_bg", "ex_not_bg_opacity", "ex_not_bd", "ex_radius", "ex_meta", "ex_timestamp",
    "ex_kpi_text_color", "ex_kpi_val_size", "ex_kpi_val_color",
    "ex_kpi_label_size", "ex_kpi_label_upper",
    "ex_kpi_pos_color", "ex_kpi_neg_color",
    "ex_kpi_val_align", "ex_kpi_label_align", "ex_kpi_gap", "ex_kpi_pad",
    "ex_slicer_bg", "ex_slicer_bd", "ex_slicer_text", "ex_slicer_accent",
    "ex_slicer_label_size", "ex_slicer_label_color",
    "ex_slicer_value_size", "ex_slicer_value_color",
    "ex_tab_text", "ex_tab_active_text", "ex_tab_active_bg",
    "ex_title_font", "ex_title_style", "ex_title_size", "ex_title_color",
    "ex_title_align", "ex_title_gap", "ex_title_pad", "ex_title_bg_transparent",
    "ex_notes_font", "ex_notes_style", "ex_notes_size", "ex_notes_color",
    "ex_chart_image", "ex_chart_image_opacity", "ex_chart_blend",
    "ex_chart_image_fit", "ex_chart_image_position",
    "ex_chart_image_overrides",
    "ex_kpi_image", "ex_kpi_image_opacity", "ex_kpi_blend",
    "ex_kpi_image_fit", "ex_kpi_image_position",
    "ex_title_image", "ex_title_image_opacity", "ex_title_blend",
    "ex_title_image_fit", "ex_title_image_position",
})

# Image data URIs can be several megabytes. Routine KPI or slicer DOM patches
# must never resend them through QWebChannel; only an explicit image edit or
# reset marks these keys as changed. Per-chart overrides are handled separately
# so the full image map is never part of an ordinary style message.
_LIVE_STYLE_IMAGE_KEYS = frozenset({
    "ex_bg_image",
    "ex_chart_image", "ex_kpi_image", "ex_title_image",
    "ex_chart_image_overrides",
})

# The colour keys the dashboard's own picker and the preset gallery write.
#
# These are the EXPORT palette, and that is now the ONLY palette the dashboard
# shows. The page used to keep two: the canvas resolved most colours from the
# live app theme while the file was written from the stored values, which is why
# light mode looked broken (a near-black #1b2245 card with #f5f7ff text on a
# #f1f5f9 window) and why a preset could be selected in the gallery yet not
# appear on the board.
#
# The canvas renders the real report, so the board and the file are the same
# document: the export palette it is, by construction. The palette's DEFAULTS
# follow the app theme (light app -> light board, per the user's 2026-11-24
# directive); any key the user set explicitly is stored and always wins, so a
# chosen preset stays exactly as chosen in either mode.
_OVERRIDABLE_COLORS = (
    "ex_bg", "ex_card", "ex_kpi", "ex_border", "ex_text", "ex_accent",
    "ex_not_bg", "ex_not_bd", "ex_title_color", "ex_notes_color",
    "ex_kpi_text_color", "ex_kpi_val_color",
    "ex_kpi_pos_color", "ex_kpi_neg_color",
    "ex_slicer_bg", "ex_slicer_bd", "ex_slicer_text", "ex_slicer_accent",
    "ex_slicer_label_color", "ex_slicer_value_color",
    "ex_tab_text", "ex_tab_active_text", "ex_tab_active_bg",
)

# Style keys that a quick theme must NOT touch, because they are not colours:
# a theme is a palette, and silently re-sizing every KPI label or resetting the
# background image would undo work the user did after picking the theme.
_NON_COLOUR_STYLE_KEYS = (
    "ex_density", "ex_radius", "ex_chart_h", "ex_width", "ex_meta",
    "ex_timestamp",
    "ex_kpi_val_size", "ex_kpi_label_size", "ex_kpi_label_upper",
    "ex_title_font", "ex_title_style", "ex_title_size",
    "ex_notes_font", "ex_notes_style", "ex_notes_size", "ex_not_bg_opacity",
    "ex_bg_image", "ex_bg_image_opacity", "ex_bg_blend",
    "ex_chart_image", "ex_chart_image_opacity", "ex_chart_blend",
    "ex_chart_image_fit", "ex_chart_image_position",
    "ex_kpi_image", "ex_kpi_image_opacity", "ex_kpi_blend",
    "ex_kpi_image_fit", "ex_kpi_image_position",
    "ex_title_image", "ex_title_image_opacity", "ex_title_blend",
    "ex_title_image_fit", "ex_title_image_position",
)


# A card uid, so the timestamp participates in geometry/drag like any tile.
_TIMESTAMP_UID = "__timestamp__"


def _to_epoch_ms(value) -> int | None:
    """A date/datetime (or ISO string) as epoch milliseconds, or None.

    Temporal slider bounds must be numbers: `<input type="range">` can only
    travel over a numeric range, and an ISO string in `min`/`max` silently
    degrades to a date picker. Navigation is a display concern, so the slider
    works in epoch ms and converts back to a timestamp for the filter payload.
    """
    if value in (None, ""):
        return None
    try:
        import datetime as _dt
        if isinstance(value, _dt.datetime):
            moment = value
        elif isinstance(value, _dt.date):
            moment = _dt.datetime(value.year, value.month, value.day)
        else:
            text = str(value).strip().replace("Z", "+00:00")
            try:
                moment = _dt.datetime.fromisoformat(text)
            except ValueError:
                moment = _dt.datetime.strptime(text[:10], "%Y-%m-%d")
        if moment.tzinfo is not None:
            moment = moment.astimezone(_dt.timezone.utc).replace(tzinfo=None)
        return int(moment.replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)
    except Exception:
        return None


def _load_saved_tiles(sm: dict) -> dict:
    """Per-card tiling geometry saved with a session, or {} when absent.

    Stored inside the existing ``grid_fullwidth_json`` blob rather than a new DB
    column: it is the same concept (per-card grid placement) and the session
    schema already carries it, so this needs no migration. The legacy
    full-width map is honoured too, so a session saved by the pre-tiling build
        still opens with its wide charts spanning the full row instead of
        silently losing that choice.
    """
    try:
        raw = json.loads(sm.get("grid_fullwidth_json", "{}"))
    except (json.JSONDecodeError, TypeError, AttributeError):
        return {}
    if not isinstance(raw, dict):
        return {}

    cols = int(sm.get("grid_cols_n", 2) or 2)
    cols = max(1, cols)
    legacy_grid = tile_geometry.is_grid_shaped(
        {uid: value for uid, value in raw.items()
         if uid not in {_TITLE_UID, _MODE_KEY}}, cols)
    markerless_free = (_MODE_KEY not in raw and not legacy_grid and any(
        isinstance(value, dict) and "x" in value for value in raw.values()))
    tiles: dict = {}
    for uid, val in raw.items():
        # The free-canvas mode marker is a bare string, not a tile. Passing it
        # through would otherwise fall into the legacy-boolean branch below and
        # become a bogus full-width cell, so it is skipped here.
        if uid == _MODE_KEY:
            continue
        # Free-canvas x/w are fractions. Coercing them to int() collapses any
        # fractional placement to zero (e.g. x=.5,w=.5 becomes x=0,w=0), which
        # then clamps every restored card to the left edge at minimum width.
        # Preserve free-form numbers for every entity, not only the title band.
        if isinstance(val, dict) and "x" in val:
            free_canvas = raw.get(_MODE_KEY) in _FREE_MODES or markerless_free
            if uid == _TITLE_UID or free_canvas:
                try:
                    geom = {k: float(val.get(k, d))
                            for k, d in (("x", 0.0), ("y", 0.0),
                                         ("w", 1.0), ("h", 120.0))}
                    if all(math.isfinite(v) for v in geom.values()):
                        tiles[uid] = geom
                except (TypeError, ValueError, OverflowError):
                    continue
            else:
                # Marker-less sessions used integer grid cells. Keep that
                # legacy interpretation and let the existing grid migration
                # convert it once in _current_geometry.
                try:
                    tiles[uid] = {"x": int(val.get("x", 0)),
                                  "y": int(val.get("y", 0)),
                                  "w": int(val.get("w", 1)),
                                  "h": int(val.get("h", 1))}
                except (TypeError, ValueError, OverflowError):
                    continue
        elif val:
            # Legacy boolean: "this chart spans the whole row".
            tiles[uid] = {"x": 0, "y": -1, "w": cols, "h": 1}
    tiles = _densify_legacy_tiles(tiles, cols)
    # Reattach the marker after densification (which only accepts geometry
    # dictionaries). It prevents a later _current_geometry call from applying
    # the old grid heuristic to a valid free-canvas arrangement.
    if raw.get(_MODE_KEY) in _FREE_MODES:
        tiles[_MODE_KEY] = raw[_MODE_KEY]
    elif markerless_free:
        tiles[_MODE_KEY] = _FREE_MODE
    return tiles


def _densify_legacy_tiles(tiles: dict, cols: int) -> dict:
    """Give legacy full-width entries a real row index.

    They were stored with y=-1 because the old grid worked out rows itself.
    Placing them in list order from the top preserves the arrangement those
    sessions were saved with.
    """
    out: dict = {}
    y = 0
    for uid, g in tiles.items():
        if g["y"] < 0:
            out[uid] = {"x": 0, "y": y, "w": cols, "h": 1}
            y += 1
        else:
            out[uid] = g
    return out


def _kpi_key(uid: str) -> str | None:
    """The persisted KPI key for a canvas uid, or None if it is not a KPI.

    Two spellings reach this module and they have to be reconciled here.

    The canvas overlay tags a KPI card with ``data-kpi="0"`` and reports it as
    ``kpi:0`` -- the prefix keeps a KPI distinguishable from a chart uid
    without the JS having to know how charts are keyed. The persisted blob and
    the report writer both key KPIs by the bare index, so ``kpi:0`` and ``"0"``
    have to be recognised as the same tile.

    Getting this wrong is quiet rather than loud: an unrecognised ``kpi:0`` is
    filed as a chart uid, fails the "is this chart still here" check a line
    later, and is dropped -- so a KPI drag simply does nothing, every time.
    """
    if not isinstance(uid, str) or not uid:
        return None
    if uid.isdigit():
        return uid
    if uid.startswith("kpi:") and uid[4:].isdigit():
        return uid[4:]
    return None


def _is_kpi_key(key: str) -> bool:
    """True for a KPI tile key, in either the persisted or the canvas spelling."""
    return _kpi_key(key) is not None


def _slicer_key(uid: str) -> str | None:
    """The persisted slicer key for a canvas uid, or None if it is not one.

    The exact analogue of :func:`_kpi_key`, and for the same reason. The
    overlay tags a slicer card with ``data-slicer="0"`` and reports
    ``slicer:0``; the persisted blob keys it by the bare index.

    This function is what stops a slicer from being silently lost. Without it
    ``slicer:0`` is not a KPI key, so it falls through to the CHART partition,
    fails the "is this chart still here" filter, and is dropped -- so a slicer
    drag would do nothing, every single time, with no error anywhere.
    """
    if not isinstance(uid, str) or not uid:
        return None
    if uid.isdigit():
        return None                 # a bare digit is a KPI, never a slicer
    if uid.startswith("slicer:") and uid[7:].isdigit():
        return uid[7:]
    return None


def _is_slicer_key(key: str) -> bool:
    """True for a slicer tile key, in either the persisted or canvas spelling."""
    return _slicer_key(key) is not None


def _is_user_override(bridge, key: str, stored) -> bool:
    """True when *stored* differs from the built-in default.

    The picker is the only writer of these keys, so "differs from default" is
    exactly "the user set it". Used to decide whether Reset should clear a key.
    """
    return stored != _STYLE_DEFAULTS.get(key)


from desktop.widgets.page_tab_bar import _ResizableTabButton, _PageTabBar  # noqa: E402,F401

def is_cloud_source(source_spec: Optional[dict] = None, data_model: Any = None) -> bool:
    """Return True when *source_spec* or *data_model* references a connected cloud source."""
    if isinstance(source_spec, dict):
        if str(source_spec.get("kind") or "").strip().lower() == "cloud":
            return True
        cref = source_spec.get("cloud_ref")
        if isinstance(cref, dict) and cref.get("file_id"):
            return True
        if isinstance(source_spec.get("cloud_sources"), dict) and source_spec["cloud_sources"]:
            return True
        cspec = source_spec.get("compose_spec")
        if isinstance(cspec, dict) and isinstance(cspec.get("cloud_sources"), dict) and cspec["cloud_sources"]:
            return True
    if data_model is not None and getattr(data_model, "tables", None):
        for tmeta in data_model.tables.values():
            tcref = getattr(tmeta, "cloud_ref", None)
            if isinstance(tcref, dict) and tcref.get("file_id"):
                return True
    return False


class _DashboardCloudReadWorker(QThread):
    """Load a downloaded cloud file off the Qt main thread while preserving sheet_name."""

    loaded = Signal(object, object, object)  # (pl.DataFrame, PolarsDataset, source_spec)
    failed = Signal(str)

    def __init__(self, file_path: str, *, sheet_name=None, parent=None) -> None:
        super().__init__(parent)
        self._file_path = str(file_path or "")
        self._sheet_name = sheet_name

    def run(self) -> None:
        try:
            from services.session_refresh_service import load_replacement_file
            df, polars_ds, new_spec = load_replacement_file(
                self._file_path, sheet_name=self._sheet_name
            )
            self.loaded.emit(df, polars_ds, new_spec)
        except Exception as exc:
            log.error("Dashboard cloud file read failed: %s", exc)
            self.failed.emit(str(exc))


class _SessionAutoLoadWorker(QThread):
    """Background worker that reloads a saved session's dataset via auto_load_session_dataset."""

    finished_result = Signal(int, dict)

    def __init__(
        self,
        token: int,
        source_spec: Optional[dict],
        *,
        pipeline_json: str = "[]",
        session_meta: Optional[dict] = None,
        session_charts: Optional[list] = None,
        override_path: Optional[str] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._token = int(token)
        self._source_spec = dict(source_spec) if isinstance(source_spec, dict) else {}
        self._pipeline_json = str(pipeline_json or "[]")
        self._session_meta = dict(session_meta) if isinstance(session_meta, dict) else {}
        self._session_charts = list(session_charts or [])
        self._override_path = override_path

    def run(self) -> None:
        try:
            from services.session_refresh_service import auto_load_session_dataset
            result = auto_load_session_dataset(
                self._source_spec,
                pipeline_json=self._pipeline_json,
                session_meta=self._session_meta,
                session_charts=self._session_charts,
                override_path=self._override_path,
                save_bundle=True,
            )
            if not isinstance(result, dict):
                result = {"ok": False, "reason": "error", "error": "Unexpected autoload result."}
        except Exception as exc:
            log.error("Session dataset auto-load failed: %s", exc, exc_info=True)
            result = {"ok": False, "reason": "error", "error": str(exc)}
        try:
            self.finished_result.emit(self._token, result)
        except RuntimeError:
            pass


class DashboardPage(QWidget):
    """Dashboard page: chart grid, KPIs, and export."""

    navigate_requested = Signal(str)
    # A short, non-modal progress/notice line (main window shows it in the
    # status bar). Used for things the user should KNOW about but need not act
    # on -- e.g. a decorative image that could not be embedded.
    status_message = Signal(str)

    def __init__(self, bridge: SessionBridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._color_swatches: dict[str, QPushButton] = {}
        self._viewing_saved = False
        # Encoded background images, keyed by (path, mtime, size). The report is
        # rebuilt on every settings tweak, and base64-encoding a photo each time
        # would put a visible stall on dragging the opacity slider.
        self._bg_image_cache: dict[tuple, str] = {}
        # Set while the panel widgets are being written FROM the bridge, so the
        # change signals that fires are not mistaken for user edits.
        self._syncing_widgets = False
        self._needs_refresh = False
        self._rendered_uids = None
        self._rendered_fig_sigs: dict[str, tuple] = {}
        self._last_board_context = None
        self._rendered_payload_cols: frozenset = frozenset()
        self._inflight_payload_cols: set[str] = set()
        self._payload_col_token = 0
        self._payload_col_workers: list = []
        self._pushdown_mode = False
        self._pushdown_token = 0
        self._pushdown_worker = None
        self._autoload_token = 0
        self._autoload_worker = None
        self._autoload_session_ctx: dict = {}
        self._pushdown_timer = QTimer(self)
        self._pushdown_timer.setSingleShot(True)
        self._pushdown_timer.setInterval(45)
        self._pushdown_timer.timeout.connect(self._run_pushdown_slicers)
        self._row_count_cache = None
        self._slicer_state_signature = self._slicer_signature(
            self.bridge.get("slicers", []) or [])
        # The in-memory slicer map is the one _persist_geometry WRITES, and it
        # was never seeded from the saved blob: it started life empty, so the
        # first persist of any kind erased every stored slicer placement. Seeded
        # here once, from the same keys the persisted format uses.
        self._slicer_geom = {
            str(key)[7:]: dict(value)
            for key, value in (self.bridge.get("tile_geometry", {}) or {}).items()
            if isinstance(key, str) and key.startswith("slicer:")
            and isinstance(value, dict)
        }

        self._build_ui()
        self._connect_signals()
        self._refresh_charts()
        self._refresh_kpis()
        # After _build_ui, because it is what creates self.slicer_count.
        self._refresh_slicer_count()
        self._refresh_story_ui()

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(12)

        # -- Header --
        header = QHBoxLayout()
        title_wrap, _title_lbl = make_icon_title(
            "nav.dashboard", "Board Canvas", icon_size=30, title_class="pageTitle"
        )
        header.addWidget(title_wrap)
        header.addStretch()

        self.btn_tidy = QPushButton("Tidy Layout")
        _ico_tidy = get_icon("canvas.tidy_layout")
        if not _ico_tidy.isNull():
            self.btn_tidy.setIcon(_ico_tidy)
            self.btn_tidy.setIconSize(QSize(20, 20))
        self.btn_tidy.setProperty("kind", "secondary")
        self.btn_tidy.setToolTip(
            "Re-flow every card into a clean board, keeping the order you\n"
            "can see and the size you gave each card.\n\n"
            "Cards are placed by dragging them anywhere, resized from any\n"
            "edge or corner, and nudged with the arrow keys\n"
            "(hold Shift for a bigger step). Drag a card's grip, or\n"
            "anywhere on its background, to move it.")
        header.addWidget(self.btn_tidy)

        # Edit / Preview. The whole switch between editing and seeing the
        # finished report, and deliberately NOT a second rendering: it toggles
        # one CSS class on the report document, so the two modes are the same
        # DOM and cannot drift. See ReportCanvas.
        self.btn_mode = QPushButton("Preview")
        _ico_prev = get_icon("canvas.preview")
        if not _ico_prev.isNull():
            self.btn_mode.setIcon(_ico_prev)
            self.btn_mode.setIconSize(QSize(20, 20))
        self.btn_mode.setCheckable(True)
        self.btn_mode.setProperty("kind", "secondary")
        self.btn_mode.setToolTip(
            "Hide the editing handles to see the report exactly as it will "
            "be exported.\nNothing is re-rendered -- this is the same page.")
        self.btn_mode.toggled.connect(self._on_mode_toggled)
        header.addWidget(self.btn_mode)

        self.btn_export = QPushButton("Export HTML")
        _ico_html = get_icon("canvas.export_html")
        if not _ico_html.isNull():
            self.btn_export.setIcon(_ico_html)
            self.btn_export.setIconSize(QSize(20, 20))
        self.btn_export.setProperty("kind", "primary")
        header.addWidget(self.btn_export)

        self.btn_export_png = QPushButton("Export PNG")
        _ico_png = get_icon("canvas.export_png")
        if not _ico_png.isNull():
            self.btn_export_png.setIcon(_ico_png)
            self.btn_export_png.setIconSize(QSize(20, 20))
        self.btn_export_png.setProperty("kind", "secondary")
        header.addWidget(self.btn_export_png)

        self.btn_export_pdf = QPushButton("Export PDF")
        _ico_pdf = get_icon("canvas.export_pdf")
        if not _ico_pdf.isNull():
            self.btn_export_pdf.setIcon(_ico_pdf)
            self.btn_export_pdf.setIconSize(QSize(20, 20))
        self.btn_export_pdf.setProperty("kind", "secondary")
        self.btn_export_pdf.setToolTip("Export all dashboard pages as a print-ready PDF document.")
        header.addWidget(self.btn_export_pdf)

        self.btn_update_data = QPushButton("Update Data")
        _ico_upd = get_icon("vault.sync")
        if not _ico_upd.isNull():
            self.btn_update_data.setIcon(_ico_upd)
            self.btn_update_data.setIconSize(QSize(20, 20))
        self.btn_update_data.setProperty("kind", "secondary")
        self.btn_update_data.setToolTip(
            "Replace this saved session's dataset with a newer CSV, Parquet, "
            "Excel, or database table and refresh all charts & KPIs."
        )
        self.btn_update_data.clicked.connect(self._on_open_dataset_refresh)
        header.addWidget(self.btn_update_data)

        self.btn_sync_cloud = QPushButton("Sync Cloud")
        if not _ico_upd.isNull():
            self.btn_sync_cloud.setIcon(_ico_upd)
            self.btn_sync_cloud.setIconSize(QSize(20, 20))
        self.btn_sync_cloud.setProperty("kind", "secondary")
        self.btn_sync_cloud.setToolTip(
            "Sync the latest data from Google Drive, OneDrive, or SharePoint "
            "and refresh all charts, KPIs, and slicers without blocking."
        )
        self.btn_sync_cloud.setVisible(False)
        self.btn_sync_cloud.clicked.connect(self._on_sync_cloud)
        header.addWidget(self.btn_sync_cloud)

        self.btn_save = QPushButton("Save Session")
        _ico_sv = get_icon("vault.save")
        if not _ico_sv.isNull():
            self.btn_save.setIcon(_ico_sv)
            self.btn_save.setIconSize(QSize(20, 20))
        self.btn_save.setProperty("kind", "success")
        header.addWidget(self.btn_save)
        root.addLayout(header)

        # Task 3: dataset-missing warning. A saved session whose parquet is
        # gone (deleted backup, moved profile) reopens as view-only figures:
        # slicers/KPI edits silently do nothing. This notice says so and
        # offers a jump to Upload for a re-upload, instead of leaving the
        # user wondering why the board is dead.
        _notice_row = QHBoxLayout()
        _notice_row.setContentsMargins(0, 0, 0, 0)
        _notice_row.setSpacing(8)
        self.data_notice = QLabel(parent=self)
        self.data_notice.setWordWrap(True)
        self.data_notice.setProperty("class", "warning")
        self.data_notice.setVisible(False)
        self.btn_reupload = QPushButton("📂 Locate / Re-upload Dataset")
        self.btn_reupload.setProperty("kind", "ghost")
        self.btn_reupload.setToolTip(
            "Locate the local dataset file to re-link this saved session in place.")
        self.btn_reupload.setVisible(False)
        self.btn_reupload.clicked.connect(self._on_relink_session_dataset)
        _notice_row.addWidget(self.data_notice, stretch=1)
        _notice_row.addWidget(self.btn_reupload)
        root.addLayout(_notice_row)

        # -- Split: left = controls (session/title/layout/KPIs/style),
        #    right = the live dashboard itself (charts + KPI row). The
        #    right panel IS the preview -- every left-panel control applies
        #    to it immediately via _apply_style_to_cards(), there is no
        #    separate "preview vs real" rendering path to keep in sync.
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(6)

        left_panel = self._build_left_panel()
        splitter.addWidget(left_panel)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(12)
        self._right_layout = right_layout

        # -- The live canvas -------------------------------------------------
        # The right panel IS the exported report, generated on every change and
        # loaded into a QWebEngineView. It used to be a native Qt approximation
        # (KpiCard + ChartCard tiles on a TilingCanvas), which meant the board on
        # screen and the file on disk were two different renderers -- so density,
        # corner radius, chart height, page width and both typography groups were
        # live no-ops, and the two could visibly disagree.
        #
        # Now there is exactly one document, so those settings need no wiring at
        # all: they already reach the report, and the report is what is shown.
        self.page_tabs = _PageTabBar(right_panel)
        self.page_tabs.page_selected.connect(self._switch_page)
        self.page_tabs.page_added.connect(self._page_action_add)
        self.page_tabs.page_renamed.connect(self._page_action_rename)
        self.page_tabs.page_deleted.connect(self._page_action_delete)
        self.page_tabs.page_duplicated.connect(self._page_action_duplicate)
        self.page_tabs.tab_resized.connect(self._on_tab_resized)
        right_layout.addWidget(self.page_tabs)
        self._sync_tab_accent()
        self._refresh_page_tabs()

        self.report_canvas = ReportCanvas()
        right_layout.addWidget(self.report_canvas, stretch=1)
        self._sync_tab_bar_placement(preview=False)

        self._board_history = BoardHistory(max_steps=50, coalesce_ms=300.0)
        self.report_canvas.geometry_changed.connect(self._on_canvas_geometry)
        if hasattr(self.report_canvas, "history_requested"):
            self.report_canvas.history_requested.connect(self._on_history_requested)
        self.report_canvas.notes_changed.connect(self._on_canvas_notes)
        self.report_canvas.action_requested.connect(self._on_canvas_action)
        # Without this a slicer click crosses the bridge (Python receives it)
        # and then dies: _on_canvas_slicer is never called and nothing filters.
        self.report_canvas.slicer_changed.connect(self._on_canvas_slicer)

        # Coalesced regeneration. Sliders and spin boxes stream values while the
        # user drags them, and a report rebuild is not something to do per
        # intermediate value; the two-tier delay follows the Analysis page --
        # short for discrete controls (a combo changed once), long for the
        # continuous ones.
        self._regen_fast = QTimer(self)
        self._regen_fast.setSingleShot(True)
        self._regen_fast.setInterval(_REGEN_FAST_MS)
        self._regen_fast.timeout.connect(self._regen_preview)
        self._regen_slow = QTimer(self)
        self._regen_slow.setSingleShot(True)
        self._regen_slow.setInterval(_REGEN_SLOW_MS)
        self._regen_slow.timeout.connect(self._regen_preview)
        # Monotonic request id. A render that finishes after a newer one was
        # requested is discarded, so a slow build can never overwrite a fresh
        # board with a stale one.
        self._regen_token = 0
        # 1c: the EXPORT gets its own counter. Sharing _regen_token meant a
        # debounced preview regeneration that fired while an export was
        # assembling its inputs bumped the token, so _on_export_inputs_ready
        # saw a mismatch and silently abandoned the export -- the button stayed
        # on "Working..." and nothing was written.
        self._export_token = 0
        # Per-chart style ticks (the style dialog's sliders stream while
        # dragged) coalesce here the same way settings edits do on the
        # Analysis page: the LAST style wins shortly after the user pauses,
        # instead of one meta write + regen per tick.
        self._style_debounce = QTimer(self)
        self._style_debounce.setSingleShot(True)
        self._style_debounce.setInterval(150)
        self._style_debounce.timeout.connect(self._flush_pending_style)
        self._pending_style: Optional[tuple] = None  # (uid, style)

        # Debounced draft persistence after canvas moves/resizes or card edits,
        # so an app close before the 2-minute main-window timer never reverts
        # card sizes or story cards.
        self._draft_save_timer = QTimer(self)
        self._draft_save_timer.setSingleShot(True)
        self._draft_save_timer.setInterval(1200)
        self._draft_save_timer.timeout.connect(self._flush_draft_save)
        self._preview_worker: Optional[ReportPreviewWorker] = None

        self.lbl_empty = QLabel("No charts yet. Go to Analysis to generate some!")
        self.lbl_empty.setProperty("class", "faint")
        self.lbl_empty.setStyleSheet("font-size: 13px; padding: 20px;")
        self.lbl_empty.setAlignment(Qt.AlignCenter)
        self.lbl_empty.setVisible(False)
        right_layout.addWidget(self.lbl_empty)

        splitter.addWidget(right_panel)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([340, 1020])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, stretch=1)

    def _build_left_panel(self) -> QWidget:
        """Build the scrollable control column: session/title/layout, KPI
        management, the quick themes, and the dashboard style controls.

        The sections are COLLAPSIBLE and share one row geometry (see
        ``formatting_pane``). That is the fix for the reported "clunky and
        overlapping" panel: the old version stacked eight always-open QGroupBoxes
        whose titles were drawn at a fixed top margin, so on a narrow column the
        caption sat on the first control, and ~32 rows of identical-looking
        inputs made the panel unreadable.
        """
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        # The pane is user-resizable through the splitter handle, so the
        # vertical scrollbar is the only one it should ever need. Allowing a
        # horizontal one is what let a wide control (a font combo) push the
        # content past the right edge, where it was clipped with no way to
        # scroll across to it.
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        # Keep scroll flush with the parent container & filter toolbar (no max-width gap).
        scroll.setMinimumWidth(0)

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(6, 6, 10, 6)
        layout.setSpacing(8)

        # 1. Session Info ---------------------------------------------------
        info = CollapsibleSection(
            "Session Info", expanded=True, icon="canvas.session_info"
        )
        self.session_name = QLineEdit()
        self.session_name.setPlaceholderText("Session name")
        info.add(FieldRow("Session", self.session_name,
                          "Saved with the session; used as the report title "
                          "when no title is set."))
        self.layout_mode = QComboBox()
        self.layout_mode.addItems(["Portrait", "Landscape"])
        info.add(FieldRow("Orientation", self.layout_mode,
                          "Page shape of the exported report."))
        self.chk_timestamp = None
        layout.addWidget(info)

        # 2. Title Typography -----------------------------------------------
        layout.addWidget(self._build_typography_group(
            "Title Typography", prefix="ex_title", expanded=False,
            icon="canvas.title_typography",
        ))

        # 3. KPI Cards ------------------------------------------------------
        kpi_group = CollapsibleSection(
            "KPI Cards", expanded=True, icon="canvas.kpi_cards"
        )
        self.btn_add_kpi = QPushButton("+ Add KPI")
        self.btn_add_kpi.setProperty("kind", "primary")
        self.btn_add_kpi.clicked.connect(self._on_add_kpi)
        self.btn_add_kpi.setToolTip(
            "Add a KPI card: totals, averages, shares, period-over-period change,\n"
            "sparkline trends, and per-card appearance.")
        kpi_group.add(self.btn_add_kpi)
        kpi_hint = QLabel(
            "Hover any KPI card on the canvas to edit its metric, sparkline "
            "trend, or appearance.")
        kpi_hint.setWordWrap(True)
        kpi_hint.setProperty("class", "faint")
        kpi_hint.setStyleSheet("font-size: 11px;")
        kpi_group.add(kpi_hint)
        layout.addWidget(kpi_group)

        # 4. Slicers --------------------------------------------------------
        slicer_group = CollapsibleSection(
            "Slicers", expanded=True, icon="canvas.slicers"
        )
        self.btn_add_slicer = QPushButton("+ Add Slicer")
        self.btn_add_slicer.setProperty("kind", "primary")
        self.btn_add_slicer.clicked.connect(self._on_add_slicer)
        self.btn_add_slicer.setToolTip(
            "Add a filter control. Choose a column, scope, and per-slicer\n"
            "card appearance. Active slicers dynamically cascade options.")
        slicer_group.add(self.btn_add_slicer)
        self.slicer_count = QLabel("")
        self.slicer_count.setWordWrap(True)
        self.slicer_count.setStyleSheet("font-size: 11px;")
        slicer_group.add(self.slicer_count)
        slicer_hint = QLabel(
            "Hover any slicer card on the canvas to edit its filter, scope, "
            "appearance, or clear/remove it.")
        slicer_hint.setWordWrap(True)
        slicer_hint.setProperty("class", "faint")
        slicer_hint.setStyleSheet("font-size: 11px;")
        slicer_group.add(slicer_hint)
        layout.addWidget(slicer_group)

        # 5. Notes Typography (includes Background & Border) ----------------
        layout.addWidget(self._build_typography_group(
            "Notes Typography", prefix="ex_notes", expanded=False,
            icon="canvas.notes_typography",
        ))

        # 5b. Page Tabs (Typography, Export Position & Background Image/GIF)
        layout.addWidget(self._build_page_tabs_section())

        # 8. Story & Visual Cards -------------------------------------------
        story_group = CollapsibleSection(
            "Story & Visual Cards", expanded=False, icon="canvas.story_visual_cards"
        )
        self.btn_add_story = QPushButton("＋ Add Text / Image Card")
        self.btn_add_story.setProperty("kind", "primary")
        self.btn_add_story.setToolTip(
            "Add a standalone storytelling text card, image banner, or combined visual card."
        )
        self.btn_add_story.clicked.connect(self._on_add_story_card)
        story_group.add(self.btn_add_story)

        story_row = QWidget()
        story_row_l = QHBoxLayout(story_row)
        story_row_l.setContentsMargins(0, 0, 0, 0)
        story_row_l.setSpacing(6)
        self.story_selector = QComboBox()
        self.btn_edit_story = QPushButton("\u270e Edit")
        self.btn_edit_story.setProperty("kind", "ghost")
        self.btn_edit_story.clicked.connect(self._on_edit_selected_story_card)
        self.btn_rm_story = QPushButton("\u2715")
        self.btn_rm_story.setProperty("kind", "ghost")
        self.btn_rm_story.setFixedWidth(30)
        self.btn_rm_story.setToolTip("Remove selected story card")
        self.btn_rm_story.clicked.connect(self._on_remove_selected_story_card)
        story_row_l.addWidget(self.story_selector, stretch=1)
        story_row_l.addWidget(self.btn_edit_story)
        story_row_l.addWidget(self.btn_rm_story)
        story_group.add(story_row)

        self.story_count = QLabel("No story cards yet.")
        self.story_count.setProperty("class", "muted")
        self.story_count.setWordWrap(True)
        story_group.add(self.story_count)

        story_hint = QLabel(
            "Add standalone narrative text, image backgrounds, or both together "
            "outside charts and KPIs. Drag/resize freely on canvas."
        )
        story_hint.setWordWrap(True)
        story_hint.setProperty("class", "faint")
        story_hint.setStyleSheet("font-size: 11px;")
        story_group.add(story_hint)
        layout.addWidget(story_group)

        # 9. Quick Themes ---------------------------------------------------
        themes = CollapsibleSection(
            "Quick Themes", expanded=True, icon="canvas.quick_themes"
        )
        self.preset_gallery = PresetGallery(columns=3)
        self.preset_gallery.preset_selected.connect(self._on_preset_selected)
        themes.add(self.preset_gallery)
        self.btn_reset_style = QPushButton("Reset to defaults")
        self.btn_reset_style.setProperty("kind", "ghost")
        self.btn_reset_style.clicked.connect(self._on_reset_style)
        themes.add(self.btn_reset_style)
        layout.addWidget(themes)

        # 10. Canvas Colours ------------------------------------------------
        canvas = CollapsibleSection(
            "Canvas Colours", expanded=False, icon="canvas.canvas_colours"
        )
        for key, label in (("ex_bg", "Background"), ("ex_card", "Card"),
                           ("ex_kpi", "KPI card"), ("ex_border", "Border")):
            canvas.add(FieldRow(label, self._make_color_field(key)))
        layout.addWidget(canvas)

        # 11. Background Image & 12. Card Backgrounds -----------------------
        self._build_background_section(layout)
        self._build_card_image_section(layout)

        # The old "Layout" section (density, corner radius, chart height, page
        # width, metadata) is gone from here by request: with a free canvas the
        # card's size is set by dragging its handles, so a separate "Chart
        # height" spinbox would be a second, contradictory way to do the same
        # thing. The underlying style keys are untouched -- they are still read
        # by the exporter and still applied to the report, they just no longer
        # have a control in this panel. Tidy Layout in the header is now the
        # only layout affordance, which is what a canvas wants.

        layout.addStretch()
        self._index_sidebar_rows(layout)
        scroll.setWidget(content)

        # -- Filter toolbar ------------------------------------------------
        # The pane carries ~100 controls behind foldable sections; finding
        # "the colour swatch" meant opening five sections. A filter box
        # matches rows by their own labels, control tooltips and button
        # captions, auto-expands the sections that match and hides the
        # rest until the query is cleared. Fold/Expand live beside it.
        container = QWidget()
        container.setMinimumWidth(320)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        toolbar = QFrame()
        toolbar.setObjectName("sidebarFilterBar")
        tb = QHBoxLayout(toolbar)
        tb.setContentsMargins(6, 4, 6, 4)
        tb.setSpacing(6)
        self.sidebar_filter = QLineEdit()
        self.sidebar_filter.setPlaceholderText("Filter settings…")
        self.sidebar_filter.setClearButtonEnabled(True)
        self.sidebar_filter.setToolTip(
            "Show only the settings whose label, button or tooltip mentions\n"
            "what you type. Matching sections expand; the rest hide. "
            "Clear the box to restore everything.")
        self.sidebar_filter.textChanged.connect(
            self._on_sidebar_filter_changed)
        tb.addWidget(self.sidebar_filter, 1)
        self.btn_sidebar_expand = QPushButton("Expand")
        self.btn_sidebar_expand.setProperty("kind", "ghost")
        self.btn_sidebar_expand.setToolTip(
            "Expand every visible section in this panel.")
        self.btn_sidebar_expand.clicked.connect(
            lambda: self._on_sidebar_fold_all(True))
        tb.addWidget(self.btn_sidebar_expand)
        self.btn_sidebar_fold = QPushButton("Fold")
        self.btn_sidebar_fold.setProperty("kind", "ghost")
        self.btn_sidebar_fold.setToolTip(
            "Fold every visible section in this panel.")
        self.btn_sidebar_fold.clicked.connect(
            lambda: self._on_sidebar_fold_all(False))
        tb.addWidget(self.btn_sidebar_fold)
        outer.addWidget(toolbar)
        self.sidebar_filter_status = QLabel("")
        self.sidebar_filter_status.setStyleSheet(
            "font-size: 11px; color: palette(dark); padding: 0 8px;")
        self.sidebar_filter_status.setVisible(False)
        outer.addWidget(self.sidebar_filter_status)
        outer.addWidget(scroll, 1)
        return container

    # -- Sidebar filter --------------------------------------------------

    def _index_sidebar_rows(self, layout) -> None:
        """Snapshot (section, [(row, searchable text)]) for the filter.

        Runs once, after every section has been added to the layout —
        which is why it is called with the finished layout rather than
        from each ``add`` call site.
        """
        sections = []
        for i in range(layout.count()):
            item = layout.itemAt(i)
            widget = item.widget() if item is not None else None
            if not isinstance(widget, CollapsibleSection):
                continue
            rows = []
            for j in range(widget.body_layout.count()):
                row_item = widget.body_layout.itemAt(j)
                row = row_item.widget() if row_item is not None else None
                if row is None:
                    continue
                rows.append((row, self._sidebar_row_text(row)))
            sections.append((widget, rows))
        self._sidebar_sections = sections

    @staticmethod
    def _sidebar_row_text(row) -> str:
        """Lowercased haystack for one filterable row.

        QLabel and QAbstractButton captions (FieldRow labels, plain
        buttons, checkboxes) plus every tooltip in the row — the tooltips
        are where the pane's recall keywords actually live ("colour",
        "blend", "timestamp"), so searching matches what the eye and the
        mouse both see. Line-edit *contents* are deliberately excluded:
        a typed hex code is not a setting's name.
        """
        from PySide6.QtWidgets import QAbstractButton, QLabel as _QLabel
        parts = []
        widgets = [row, *row.findChildren(QWidget)]
        for widget in widgets:
            if isinstance(widget, (_QLabel, QAbstractButton)):
                try:
                    text = widget.text()
                except Exception:
                    text = ""
                if text:
                    parts.append(str(text))
            tip = widget.toolTip()
            if tip:
                parts.append(str(tip))
        return " ".join(parts).lower()

    def _on_sidebar_filter_changed(self, text: str) -> None:
        """Handle the sidebar filter changed event."""
        query = str(text or "").strip().lower()
        sections = getattr(self, "_sidebar_sections", [])
        if not sections:
            return
        if query and getattr(self, "_pane_fold_saved", None) is None:
            # Only the fold state from BEFORE filtering started is safe to
            # restore later; re-saving mid-filter would capture the
            # auto-expanded state and the restore would be a no-op.
            self._pane_fold_saved = {
                section.title: section.btn_head.isChecked()
                for section, _rows in sections}
        total = matched = 0
        for section, rows in sections:
            any_match = False
            for row, haystack in rows:
                hit = (not query) or (query in haystack)
                row.setVisible(hit)
                if query:
                    total += 1
                    if hit:
                        matched += 1
                        any_match = True
            section.setVisible((not query) or any_match)
            if query and any_match:
                section.set_expanded(True)
        if not query:
            saved = getattr(self, "_pane_fold_saved", None)
            if saved:
                for section, _rows in sections:
                    if section.title in saved:
                        section.set_expanded(saved[section.title])
            self._pane_fold_saved = None
            self.sidebar_filter_status.setVisible(False)
            return
        self.sidebar_filter_status.setText(
            f"{matched} of {total} settings match" if matched
            else f'No settings match "{query}"')
        self.sidebar_filter_status.setVisible(True)

    def _on_sidebar_fold_all(self, expanded: bool) -> None:
        """Handle the sidebar fold all event."""
        for section, _rows in getattr(self, "_sidebar_sections", []):
            # isHidden(), not isVisible(): the latter also requires the whole
            # ancestor chain to be shown, which never happens offscreen.
            if not section.isHidden():
                section.set_expanded(bool(expanded))

    # -- Background image ------------------------------------------------

    # Cap on the embedded image. A data URI is base64, so a 12 MB photo becomes a
    # 16 MB string inside EVERY export -- and the dashboard rebuilds the report
    # on every settings tweak, so that cost is paid repeatedly. The limit is
    # enforced with a message rather than silently, because a dashboard that
    # quietly drops the background the user just picked is worse than one that
    # says the file is too large.
    # The limit and the accepted formats come from the exporter, which is the
    # component that actually validates them. They used to be three
    # independent numbers/filters (picker 4 MB + *.bmp, validator 16 MB for
    # png/jpeg/webp/gif, message "12 MiB"); a BMP passed the picker and was
    # then rejected by the validator, aborting the whole export. One source of
    # truth means the picker can no longer offer a file the export refuses.
    try:
        from modules.echarts_export import (IMAGE_FORMATS,
                                            IMAGE_MAX_RAW_BYTES)
    except Exception:                      # picker must not fail to import
        IMAGE_FORMATS = ("png", "jpeg", "jpg", "webp", "gif", "bmp")
        IMAGE_MAX_RAW_BYTES = 4 * 1024 * 1024
    _MAX_BG_IMAGE_BYTES = IMAGE_MAX_RAW_BYTES
    _BG_FILTER = ("Image Files (" +
                  " ".join(f"*.{ext}" for ext in IMAGE_FORMATS) +
                  ");;All Files (*)")

    def _image_to_data_uri(self, path: str) -> Optional[str]:
        """Read an image and return it as a data URI, or None if unusable.

        A data URI, not a path, and that is the whole point of doing it here: the
        exported HTML has to keep showing the background on another machine,
        where the chosen file does not exist. A ``file://`` URL would render
        perfectly on the author's desktop and come out blank everywhere else.

        Cached by (path, mtime, size) so dragging the opacity slider does not
        re-read and re-encode a multi-megabyte file on every value.
        """
        try:
            p = Path(path).expanduser()
            if not p.is_file():
                return None
            stat = p.stat()
            if stat.st_size > self._MAX_BG_IMAGE_BYTES:
                return None
            key = (str(p.resolve()), stat.st_mtime, stat.st_size)
            cached = self._bg_image_cache.get(key)
            if cached is not None:
                return cached
            import base64
            import mimetypes
            mime = mimetypes.guess_type(p.name)[0] or "image/png"
            data = base64.b64encode(p.read_bytes()).decode("ascii")
            uri = f"data:{mime};base64,{data}"
            self._bg_image_cache[key] = uri
            while len(self._bg_image_cache) > 16:
                self._bg_image_cache.pop(next(iter(self._bg_image_cache)), None)
            return uri
        except (OSError, ValueError):
            log.warning("background image could not be read: %s", path,
                        exc_info=True)
            return None

    def _build_background_section(self, layout) -> None:
        """Background image controls: pick, opacity, blend, clear.

        The image is composited OVER the theme colour rather than replacing it,
        which is what makes one picture work with every preset: the theme stays
        the base layer, so the report's own text colour is always sitting on a
        colour from its own palette.
        """
        section = CollapsibleSection(
            "Background Image", expanded=False, icon="canvas.background_image"
        )
        pick = QWidget()
        pick_row = QHBoxLayout(pick)
        pick_row.setContentsMargins(0, 0, 0, 0)
        pick_row.setSpacing(6)
        self.btn_bg_image = QPushButton("Choose image...")
        self.btn_bg_image.setProperty("kind", "ghost")
        self.btn_bg_image.clicked.connect(self._on_choose_bg_image)
        self.btn_bg_image.setToolTip(
            "Use an image behind the whole report.\n\nIt is layered over the "
            "theme colour, so it works with every theme, and it is embedded "
            "into the exported file rather than linked -- the saved HTML shows "
            "the same background on any machine.")
        pick_row.addWidget(self.btn_bg_image)
        self.btn_bg_clear = QPushButton("Clear")
        self.btn_bg_clear.setProperty("kind", "ghost")
        self.btn_bg_clear.clicked.connect(self._on_clear_bg_image)
        self.lbl_bg_image = QLabel("No image")
        self.lbl_bg_image.setProperty("class", "faint")
        self.lbl_bg_image.setWordWrap(True)
        self.lbl_bg_image.setStyleSheet("font-size: 11px;")
        pick_row.addWidget(self.lbl_bg_image, stretch=1)
        section.add(pick)

        self.ex_bg_image_opacity = QSpinBox()
        self.ex_bg_image_opacity.setRange(0, 100)
        self.ex_bg_image_opacity.setSuffix(" %")
        self.ex_bg_image_opacity.setValue(int(self.bridge.get(
            "ex_bg_image_opacity",
            _STYLE_DEFAULTS["ex_bg_image_opacity"]) or 0))
        self.ex_bg_image_opacity.valueChanged.connect(
            lambda v: self._on_field_changed("ex_bg_image_opacity", v,
                                             continuous=True))
        section.add(FieldRow(
            "Opacity", self.ex_bg_image_opacity,
            "How strongly the image shows through the theme colour. Low values "
            "keep the report readable; a busy photo at 100% is not."))

        self.ex_bg_blend = QComboBox()
        self.ex_bg_blend.addItems(["Normal", "Multiply", "Screen", "Overlay",
                                   "Soft light", "Luminosity", "Darken",
                                   "Lighten"])
        _blend_keys = {"normal": 0, "multiply": 1, "screen": 2, "overlay": 3,
                       "soft light": 4, "soft-light": 4, "luminosity": 5,
                       "darken": 6, "lighten": 7}
        current_blend = str(self.bridge.get(
            "ex_bg_blend", _STYLE_DEFAULTS["ex_bg_blend"]) or "normal").lower()
        self.ex_bg_blend.setCurrentIndex(_blend_keys.get(current_blend, 0))
        self.ex_bg_blend.currentTextChanged.connect(
            lambda v: self._on_field_changed(
                "ex_bg_blend", v.lower().replace(" ", "-")))
        section.add(FieldRow(
            "Blend", self.ex_bg_blend,
            "How the image mixes with the theme colour. Multiply darkens a "
            "light theme, screen lightens a dark one, and Normal is the "
            "plain overlay."))
        layout.addWidget(section)
        self._refresh_bg_image_label()

    # Card kinds with independent image, opacity, and blend style keys.
    _CARD_IMAGE_GROUPS = (("charts", "Chart cards", "ex_chart"),
                          ("kpi", "KPI cards", "ex_kpi"),
                          ("title", "Title card", "ex_title"))

    def _build_card_image_section(self, layout) -> None:
        """Independent card background images with per-kind appearance.

        The page Background Image and this are deliberately two separate
        settings rather than one image with a "where" switch. They solve
        different problems: the page image dresses the whole report, while this
        image, opacity and blend are stored independently for chart, KPI and
        title cards. The old shared-image fields are retained only for loading
        sessions saved before this per-kind model existed.
        """
        section = CollapsibleSection(
            "Card Backgrounds", expanded=False, icon="canvas.card_backgrounds"
        )
        pick = QWidget()
        pick_row = QHBoxLayout(pick)
        pick_row.setContentsMargins(0, 0, 0, 0)
        pick_row.setSpacing(6)
        self.btn_card_image = QPushButton("Choose image...")
        self.btn_card_image.setProperty("kind", "ghost")
        self.btn_card_image.clicked.connect(self._on_choose_card_image)
        self.btn_card_image.setToolTip(
            "Choose an image for the card type selected below. Each type has "
            "its own image, opacity and blend. Images are embedded in exports.")
        pick_row.addWidget(self.btn_card_image)
        self.btn_card_image_clear = QPushButton("Clear")
        self.btn_card_image_clear.setProperty("kind", "ghost")
        self.btn_card_image_clear.clicked.connect(self._on_clear_card_image)
        self.lbl_card_image = QLabel("No image")
        self.lbl_card_image.setProperty("class", "faint")
        self.lbl_card_image.setWordWrap(True)
        self.lbl_card_image.setStyleSheet("font-size: 11px;")
        pick_row.addWidget(self.lbl_card_image, stretch=1)
        section.add(pick)

        self.card_image_group = QComboBox()
        for key, label, _prefix in self._CARD_IMAGE_GROUPS:
            self.card_image_group.addItem(label, key)
        self.card_image_group.currentIndexChanged.connect(
            lambda _index: self._sync_card_image_controls())
        section.add(FieldRow(
            "Card type", self.card_image_group,
            "Choose which card type to edit. Each type has independent settings."))

        self.card_image_target = QComboBox()
        self.card_image_target.addItem("All chart cards", "*")
        self.card_image_target.currentIndexChanged.connect(
            lambda _index: self._sync_card_image_controls())
        self.card_image_target_row = FieldRow(
            "Chart card", self.card_image_target,
            "Apply image settings to every chart card or choose one chart. "
            "A chart-specific image and appearance are saved with the session.")
        section.add(self.card_image_target_row)

        self.ex_card_image_opacity = QSpinBox()
        self.ex_card_image_opacity.setRange(0, 100)
        self.ex_card_image_opacity.setSuffix(" %")
        self.ex_card_image_opacity.setValue(int(self.bridge.get(
            "ex_card_image_opacity",
            _STYLE_DEFAULTS["ex_card_image_opacity"]) or 0))
        self.ex_card_image_opacity.valueChanged.connect(
            lambda _v: self._on_card_image_appearance_changed())
        section.add(FieldRow(
            "Opacity", self.ex_card_image_opacity,
            "How strongly the picture shows through the card colour. Keep it "
            "low: the text on the card is the content, the picture is the "
            "texture behind it."))

        self.ex_card_blend = QComboBox()
        self.ex_card_blend.addItems(["Normal", "Multiply", "Screen", "Overlay",
                                     "Soft light", "Luminosity", "Darken",
                                     "Lighten"])
        _card_blend_keys = {"normal": 0, "multiply": 1, "screen": 2,
                            "overlay": 3, "soft light": 4, "soft-light": 4,
                            "luminosity": 5, "darken": 6, "lighten": 7}
        self.ex_card_blend.setCurrentIndex(0)
        self.ex_card_blend.currentTextChanged.connect(
            lambda _v: self._on_card_image_appearance_changed())
        section.add(FieldRow(
            "Blend", self.ex_card_blend,
            "How the picture mixes with the card colour. Soft light and "
            "overlay sit a texture on top without washing out the number; "
            "Multiply darkens a light card."))

        self.ex_card_image_fit = QComboBox()
        self.ex_card_image_fit.addItems(["Cover", "Contain", "Stretch", "Tile"])
        self.ex_card_image_fit.currentTextChanged.connect(
            lambda _v: self._on_card_image_appearance_changed())
        section.add(FieldRow(
            "Fit", self.ex_card_image_fit,
            "Cover fills the card and crops edges; Contain shows the full image; "
            "Tile repeats it at its natural size."))

        self.ex_card_image_position = QComboBox()
        self.ex_card_image_position.addItems([
            "center", "top", "bottom", "left", "right",
            "top left", "top right", "bottom left", "bottom right",
        ])
        self.ex_card_image_position.currentTextChanged.connect(
            lambda _v: self._on_card_image_appearance_changed())
        section.add(FieldRow(
            "Position", self.ex_card_image_position,
            "Choose the focal point used when Cover crops the image."))
        layout.addWidget(section)
        self._refresh_chart_image_targets()
        self._sync_card_image_controls()

    def _selected_card_image_group(self) -> tuple[str, str]:
        """Perform selected card image group."""
        group = str(self.card_image_group.currentData() or "charts")
        prefix = next((prefix for key, _label, prefix in self._CARD_IMAGE_GROUPS
                       if key == group), "ex_chart")
        return group, prefix

    def _refresh_chart_image_targets(self) -> None:
        """Refresh chart image targets."""
        if not hasattr(self, "card_image_target"):
            return
        selected = self.card_image_target.currentData()
        charts = self.bridge.get("charts", []) or []
        with block_signals(self.card_image_target):
            self.card_image_target.clear()
            self.card_image_target.addItem("All chart cards", "*")
            for item in charts:
                try:
                    uid, title = str(item[0]), str(item[1])
                except (TypeError, IndexError):
                    continue
                self.card_image_target.addItem(title or uid, uid)
            index = self.card_image_target.findData(selected)
            self.card_image_target.setCurrentIndex(index if index >= 0 else 0)

    def _selected_card_image_config(self) -> dict:
        """Perform selected card image config."""
        group, prefix = self._selected_card_image_group()
        if group == "charts":
            target = str(self.card_image_target.currentData() or "*")
            overrides = self.bridge.get("ex_chart_image_overrides", {}) or {}
            if target != "*" and isinstance(overrides, dict) and target in overrides:
                config = dict(overrides.get(target) or {})
                return {
                    "image": config.get("image", ""),
                    "image_name": config.get("image_name", ""),
                    "opacity": config.get("opacity", 35),
                    "blend": config.get("blend", "normal"),
                    "fit": config.get("fit", "cover"),
                    "position": config.get("position", "center"),
                }
        return {
            "image": self.bridge.get(f"{prefix}_image", ""),
            "image_name": self.bridge.get(f"{prefix}_image_name", ""),
            "opacity": self.bridge.get(f"{prefix}_image_opacity", 35),
            "blend": self.bridge.get(f"{prefix}_blend", "normal"),
            "fit": self.bridge.get(f"{prefix}_image_fit", "cover"),
            "position": self.bridge.get(f"{prefix}_image_position", "center"),
        }

    def _store_selected_card_image_config(self, config: dict) -> tuple[str, ...]:
        """Perform store selected card image config."""
        group, prefix = self._selected_card_image_group()
        if group == "charts":
            target = str(self.card_image_target.currentData() or "*")
            if target != "*":
                overrides = self.bridge.get("ex_chart_image_overrides", {}) or {}
                overrides = dict(overrides) if isinstance(overrides, dict) else {}
                overrides[target] = dict(config)
                self.bridge.set("ex_chart_image_overrides", overrides)
                return ("ex_chart_image_overrides",)
        self.bridge.set(f"{prefix}_image", config.get("image", ""))
        self.bridge.set(f"{prefix}_image_name", config.get("image_name", ""))
        self.bridge.set(f"{prefix}_image_opacity", config.get("opacity", 35))
        self.bridge.set(f"{prefix}_blend", config.get("blend", "normal"))
        self.bridge.set(f"{prefix}_image_fit", config.get("fit", "cover"))
        self.bridge.set(f"{prefix}_image_position", config.get("position", "center"))
        return (f"{prefix}_image", f"{prefix}_image_opacity",
                f"{prefix}_blend", f"{prefix}_image_fit",
                f"{prefix}_image_position")

    def _sync_card_image_controls(self) -> None:
        """Load the selected card kind's image and appearance into the widgets."""
        if not hasattr(self, "card_image_group"):
            return
        self._refresh_chart_image_targets()
        _group, prefix = self._selected_card_image_group()
        self.card_image_target_row.setVisible(_group == "charts")
        config = self._selected_card_image_config()
        with block_signals(self.ex_card_image_opacity, self.ex_card_blend, self.ex_card_image_fit, self.ex_card_image_position):
            self.ex_card_image_opacity.setValue(int(config.get("opacity", 35) or 0))
            blend = str(config.get("blend", "normal") or "normal").lower()
            blend_labels = {"normal": "Normal", "multiply": "Multiply",
                            "screen": "Screen", "overlay": "Overlay",
                            "soft-light": "Soft light", "luminosity": "Luminosity",
                            "darken": "Darken", "lighten": "Lighten"}
            index = self.ex_card_blend.findText(blend_labels.get(blend, "Normal"))
            self.ex_card_blend.setCurrentIndex(max(0, index))
            fit = str(config.get("fit", "cover") or "cover")
            self.ex_card_image_fit.setCurrentText({"cover": "Cover", "contain": "Contain",
                                                   "stretch": "Stretch",
                                                   "tile": "Tile"}.get(fit, "Cover"))
            position = str(config.get("position", "center") or "center")
            self.ex_card_image_position.setCurrentText(position.replace("-", " "))
        self._refresh_card_image_label()

    def _on_card_image_appearance_changed(self) -> None:
        """Handle the card image appearance changed event."""
        if getattr(self, "_syncing_widgets", False):
            return
        config = self._selected_card_image_config()
        config.update({
            "opacity": self.ex_card_image_opacity.value(),
            "blend": self.ex_card_blend.currentText().lower().replace(" ", "-"),
            "fit": self.ex_card_image_fit.currentText().lower(),
            "position": self.ex_card_image_position.currentText().lower().replace(" ", "-"),
        })
        changed = self._store_selected_card_image_config(config)
        if (changed == ("ex_chart_image_overrides",) and
                str(self.card_image_target.currentData() or "*") != "*"):
            # The image URI is already installed on that card. Appearance
            # tweaks should not copy its multi-megabyte data URI over the
            # bridge again.
            changed = ("ex_chart_image_override_appearance",)
        if not self._apply_live_style(changed):
            self._schedule_regen()

    def _sync_card_image_enabled(self) -> None:
        """Grey out what cannot act until an image is actually chosen."""
        _group, _prefix = self._selected_card_image_group()
        config = self._selected_card_image_config()
        has_image = bool(config.get("image"))
        self.ex_card_image_opacity.setEnabled(has_image)
        self.ex_card_blend.setEnabled(has_image)
        self.ex_card_image_fit.setEnabled(has_image)
        self.ex_card_image_position.setEnabled(has_image)
        # The group boxes stay enabled with no image: deciding WHERE the
        # picture will go before choosing it is a reasonable order of work, and
        # the choice is remembered either way.
        overrides = self.bridge.get("ex_chart_image_overrides", {}) or {}
        target = str(self.card_image_target.currentData() or "*") if _group == "charts" else "*"
        has_override = (target != "*" and isinstance(overrides, dict)
                        and target in overrides)
        self.btn_card_image_clear.setEnabled(has_image or has_override)

    def _refresh_card_image_label(self) -> None:
        """Show which card image is set, or that there is none."""
        group, _prefix = self._selected_card_image_group()
        config = self._selected_card_image_config()
        uri = str(config.get("image", "") or "")
        if not uri:
            overrides = self.bridge.get("ex_chart_image_overrides", {}) or {}
            target = str(self.card_image_target.currentData() or "*") if group == "charts" else "*"
            overridden = (target != "*" and isinstance(overrides, dict)
                          and target in overrides)
            self.lbl_card_image.setText("No image override" if overridden else "No image")
            self._sync_card_image_enabled()
            return
        # The SOURCE filename, not the data URI: the bridge deliberately stores
        # an embedded copy, and "data:image/png;base64,iVBOR..." is not
        # something a user can recognise as their own file.
        source = str(config.get("image_name", "") or "image")
        try:
            self.lbl_card_image.setText(
                f"{Path(source).name}  "
                f"({max(1, len(uri) // 1024)} KB embedded)")
        except (TypeError, ValueError):
            self.lbl_card_image.setText("image")
        self._sync_card_image_enabled()

    def _on_choose_card_image(self) -> None:
        """Handle the choose card image event."""
        from desktop.widgets.image_file_dialog import pick_image_file
        path = pick_image_file(
            self, "Choose a card background image", str(Path.home()),
            self._BG_FILTER)
        if not path:
            return
        uri = self._image_to_data_uri(path)
        if not uri:
            QMessageBox.warning(
                self, "Card Background Image",
                "That file could not be used.\n\n"
                f"Images up to {self._MAX_BG_IMAGE_BYTES // (1024 * 1024)} MB "
                "are embedded into the report so the exported file keeps the "
                "picture.")
            return
        config = self._selected_card_image_config()
        config["image"] = uri
        # Remembered separately, for display only: the data URI is what the
        # report needs, and a user has to be able to recognise which file it
        # came from.
        config["image_name"] = str(path)
        changed_keys = self._store_selected_card_image_config(config)
        # A new per-kind choice takes precedence over a pre-migration shared
        # image. Clearing it prevents that legacy image from leaking onto the
        # other card kinds via the export compatibility fallback.
        self.bridge.set("ex_card_image", "")
        self.bridge.set("ex_card_image_groups", "")
        self._refresh_card_image_label()
        if not self._apply_live_style(changed_keys):
            self._schedule_regen()

    def _on_clear_card_image(self) -> None:
        """Handle the clear card image event."""
        group, prefix = self._selected_card_image_group()
        config = self._selected_card_image_config()
        if group == "charts" and str(self.card_image_target.currentData() or "*") != "*":
            target = str(self.card_image_target.currentData())
            overrides = self.bridge.get("ex_chart_image_overrides", {}) or {}
            overrides = dict(overrides) if isinstance(overrides, dict) else {}
            config["image"] = ""
            config["image_name"] = ""
            overrides[target] = config
            self.bridge.set("ex_chart_image_overrides", overrides)
            changed_keys = ("ex_chart_image_overrides",)
        elif not config.get("image"):
            return
        else:
            config["image"] = ""
            config["image_name"] = ""
            changed_keys = self._store_selected_card_image_config(config)
        self._refresh_card_image_label()
        if not self._apply_live_style(changed_keys):
            self._schedule_regen()

    def _refresh_bg_image_label(self) -> None:
        """Show what the background image currently is, or that there is none."""
        uri = str(self.bridge.get("ex_bg_image", "") or "")
        if not uri:
            self.lbl_bg_image.setText("No image")
            self.btn_bg_clear.setEnabled(False)
            return
        # The label shows the SOURCE, not the data URI: the bridge deliberately
        # stores an embedded copy, and "data:image/png;base64,iVBOR..." is not
        # something a user can recognise as their own file.
        source = str(self.bridge.get("ex_bg_image_name", "") or "image")
        try:
            self.lbl_bg_image.setText(
                f"{Path(source).name}  "
                f"({max(1, len(uri) // 1024)} KB embedded)")
        except (TypeError, ValueError):
            self.lbl_bg_image.setText("image")
        self.btn_bg_clear.setEnabled(True)

    def _on_choose_bg_image(self) -> None:
        """Handle the choose bg image event."""
        from desktop.widgets.image_file_dialog import pick_image_file
        path = pick_image_file(
            self, "Choose a background image", str(Path.home()),
            self._BG_FILTER)
        if not path:
            return
        uri = self._image_to_data_uri(path)
        if not uri:
            QMessageBox.warning(
                self, "Background Image",
                "That file could not be used.\n\n"
                f"Images up to {self._MAX_BG_IMAGE_BYTES // (1024 * 1024)} MB "
                "are embedded into the report so the exported file keeps the "
                "background.")
            return
        self.bridge.set("ex_bg_image", uri)
        # Remembered separately, for display only: the data URI is what the
        # report needs, and a user has to be able to recognise which file it
        # came from.
        self.bridge.set("ex_bg_image_name", str(path))
        self._refresh_bg_image_label()
        self._schedule_regen()

    def _on_clear_bg_image(self) -> None:
        """Handle the clear bg image event."""
        if not self.bridge.get("ex_bg_image", ""):
            return
        self.bridge.set("ex_bg_image", "")
        self.bridge.set("ex_bg_image_name", "")
        self._refresh_bg_image_label()
        self._schedule_regen()

    def _build_typography_group(self, title: str, prefix: str,
                                expanded: bool = True,
                                icon: str | None = None) -> CollapsibleSection:
        """Shared (font, style, size, color) typography block.

        The title group additionally gets alignment / line gap / padding --
        the same layout model as the KPI Text section. Notes stays as-is."""
        group = CollapsibleSection(title, expanded=expanded, icon=icon)

        if prefix == "ex_title":
            self.ex_page_show_title = QCheckBox("Show title card on this page")
            self.ex_page_show_title.setChecked(self._active_page_show_title())
            self.ex_page_show_title.setToolTip(
                "Show or hide the title card on the currently selected page only.\n"
                "Other pages keep their own title card setting.")
            self.ex_page_show_title.toggled.connect(self._on_toggle_page_show_title)
            group.add(self.ex_page_show_title)

            self.dash_title = QLineEdit()
            self.dash_title.setPlaceholderText("e.g. Q1 2025 Sales Dashboard")
            group.add(FieldRow(
                "Title", self.dash_title,
                "The report's heading. Leave completely empty to reuse the session name, "
                "or type a single space (' ') for a blank card with background image support."))

        font_key = f"{prefix}_font"
        font_combo = QFontComboBox()
        font_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        font_combo.setMinimumContentsLength(10)
        font_combo.setCurrentFont(QFont(self.bridge.get(font_key, _STYLE_DEFAULTS[font_key])))
        font_combo.currentFontChanged.connect(
            lambda f, k=font_key: self._on_field_changed(k, f.family())
        )
        group.add(FieldRow("Font", font_combo))
        setattr(self, font_key, font_combo)

        style_key = f"{prefix}_style"
        style_combo = QComboBox()
        style_combo.addItems(["Normal", "Italic", "Bold"])
        style_combo.setCurrentText(self.bridge.get(style_key, _STYLE_DEFAULTS[style_key]))
        style_combo.currentTextChanged.connect(
            lambda v, k=style_key: self._on_field_changed(k, v)
        )
        group.add(FieldRow("Style", style_combo))
        setattr(self, style_key, style_combo)

        size_key = f"{prefix}_size"
        size_spin = QSpinBox()
        size_spin.setRange(8, 72)
        size_spin.setValue(int(self.bridge.get(size_key, _STYLE_DEFAULTS[size_key])))
        size_spin.valueChanged.connect(
            lambda v, k=size_key: self._on_field_changed(k, v)
        )
        group.add(FieldRow("Size", size_spin))
        setattr(self, size_key, size_spin)

        color_key = f"{prefix}_color"
        group.add(FieldRow("Color", self._make_color_field(color_key)))

        if prefix == "ex_title":
            # Title text is centered vertically and horizontally by default
            # and fixed; users adjust line gap, inner padding, and surface
            # transparency directly.
            self.chk_title_bg_transparent = QCheckBox("Transparent background")
            self.chk_title_bg_transparent.setChecked(bool(self.bridge.get(
                "ex_title_bg_transparent",
                _STYLE_DEFAULTS["ex_title_bg_transparent"])))
            self.chk_title_bg_transparent.toggled.connect(
                lambda v: self._on_field_changed("ex_title_bg_transparent", bool(v)))
            group.add(FieldRow(
                "Card surface", self.chk_title_bg_transparent,
                "Remove the title card's background fill, border, and shadow "
                "so it floats cleanly over the dashboard canvas."))
            self.ex_title_gap = QSpinBox()
            self.ex_title_gap.setRange(0, 32)
            self.ex_title_gap.setValue(int(self.bridge.get(
                "ex_title_gap", _STYLE_DEFAULTS["ex_title_gap"])))
            self.ex_title_gap.valueChanged.connect(
                lambda v: self._on_field_changed("ex_title_gap", v))
            group.add(FieldRow(
                "Line gap", self.ex_title_gap,
                "Extra line spacing for multi-line titles, in pixels. "
                "Zero keeps a single line-height."))
            self.ex_title_pad = QSpinBox()
            self.ex_title_pad.setRange(0, 32)
            self.ex_title_pad.setValue(int(self.bridge.get(
                "ex_title_pad", _STYLE_DEFAULTS["ex_title_pad"])))
            self.ex_title_pad.valueChanged.connect(
                lambda v: self._on_field_changed("ex_title_pad", v))
            group.add(FieldRow(
                "Card padding", self.ex_title_pad,
                "Inner padding of the title card in pixels. Zero removes "
                "the space between the heading and the card's edge."))

            t_img_row = QWidget()
            t_img_l = QHBoxLayout(t_img_row)
            t_img_l.setContentsMargins(0, 0, 0, 0)
            t_img_l.setSpacing(6)
            self.btn_title_image = QPushButton("Choose image...")
            self.btn_title_image.setProperty("kind", "ghost")
            self.btn_title_image.setToolTip(
                "Choose a background image or GIF for the title card. "
                "Embedded directly in HTML exports.")
            self.btn_title_image.clicked.connect(self._on_choose_title_image)
            t_img_l.addWidget(self.btn_title_image)
            self.btn_title_image_clear = QPushButton("Clear")
            self.btn_title_image_clear.setProperty("kind", "ghost")
            self.btn_title_image_clear.clicked.connect(self._on_clear_title_image)
            t_img_l.addWidget(self.btn_title_image_clear)
            self.lbl_title_image = QLabel("No image")
            self.lbl_title_image.setProperty("class", "faint")
            self.lbl_title_image.setWordWrap(True)
            self.lbl_title_image.setStyleSheet("font-size: 11px;")
            t_img_l.addWidget(self.lbl_title_image, stretch=1)
            group.add(FieldRow(
                "Background", t_img_row,
                "Optional image or GIF behind the title card. Combine with a space (' ') "
                "in Title to build a clean image banner card."))

            self.ex_title_img_opacity = QSpinBox()
            self.ex_title_img_opacity.setRange(0, 100)
            self.ex_title_img_opacity.setSuffix(" %")
            self.ex_title_img_opacity.setValue(int(self.bridge.get(
                "ex_title_image_opacity",
                _STYLE_DEFAULTS["ex_title_image_opacity"]) or 0))
            self.ex_title_img_opacity.valueChanged.connect(
                self._on_title_image_opacity_changed)
            group.add(FieldRow(
                "Image opacity", self.ex_title_img_opacity,
                "Opacity of the title card background image (0% = hidden, 100% = full)."))

        if prefix == "ex_notes":
            group.add(FieldRow("Background", self._make_color_field("ex_not_bg")))
            self.ex_not_bg_opacity = QSpinBox()
            self.ex_not_bg_opacity.setRange(0, 100)
            self.ex_not_bg_opacity.setSuffix(" %")
            _raw_not_op = self.bridge.get("ex_not_bg_opacity")
            _init_not_op = (
                int(_STYLE_DEFAULTS.get("ex_not_bg_opacity", 100))
                if _raw_not_op is None
                else max(0, min(100, int(_raw_not_op)))
            )
            self.ex_not_bg_opacity.setValue(_init_not_op)
            self.ex_not_bg_opacity.valueChanged.connect(
                lambda v: self._on_field_changed("ex_not_bg_opacity", int(v)))
            group.add(FieldRow(
                "Bg opacity", self.ex_not_bg_opacity,
                "Opacity of the chart notes background (0% = transparent, 100% = solid)."))
            group.add(FieldRow("Border", self._make_color_field("ex_not_bd")))

        return group

    _TAB_POS_ITEMS = (
        ("Top-Left", "top-left"),
        ("Top-Center", "top-center"),
        ("Top-Right", "top-right"),
        ("Bottom-Left", "bottom-left"),
        ("Bottom-Center", "bottom-center"),
        ("Bottom-Right", "bottom-right"),
    )
    _TAB_STYLE_ITEMS = (
        ("Pills", "pills"),
        ("Underline", "underline"),
        ("Segmented", "segmented"),
    )

    def _build_page_tabs_section(self) -> CollapsibleSection:
        """Collapsible controls for Page Tab buttons (typography, position, image/GIF)."""
        section = CollapsibleSection(
            "Page Tabs", expanded=False, icon="canvas.title_typography"
        )

        self.ex_tab_position = QComboBox()
        for label, key in self._TAB_POS_ITEMS:
            self.ex_tab_position.addItem(label, key)
        cur_pos = str(self.bridge.get("ex_tab_position", _STYLE_DEFAULTS["ex_tab_position"]) or "top-left").lower()
        if cur_pos == "top":
            cur_pos = "top-left"
        elif cur_pos == "bottom":
            cur_pos = "bottom-left"
        pos_idx = self.ex_tab_position.findData(cur_pos)
        self.ex_tab_position.setCurrentIndex(pos_idx if pos_idx >= 0 else 0)
        self.ex_tab_position.currentIndexChanged.connect(
            lambda _i: self._on_field_changed("ex_tab_position", self.ex_tab_position.currentData()))
        section.add(FieldRow(
            "Export position", self.ex_tab_position,
            "Where page navigation buttons appear in the exported multi-page HTML dashboard."))

        self.ex_tab_style = QComboBox()
        for label, key in self._TAB_STYLE_ITEMS:
            self.ex_tab_style.addItem(label, key)
        cur_style = str(self.bridge.get("ex_tab_style", _STYLE_DEFAULTS["ex_tab_style"]) or "pills").lower()
        st_idx = self.ex_tab_style.findData(cur_style)
        self.ex_tab_style.setCurrentIndex(st_idx if st_idx >= 0 else 0)
        self.ex_tab_style.currentIndexChanged.connect(
            lambda _i: self._on_field_changed("ex_tab_style", self.ex_tab_style.currentData()))
        section.add(FieldRow(
            "Tab style", self.ex_tab_style,
            "Visual button style in the exported HTML tab bar."))

        self.ex_tab_font = QFontComboBox()
        self.ex_tab_font.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.ex_tab_font.setMinimumContentsLength(10)
        self.ex_tab_font.setCurrentFont(QFont(self.bridge.get("ex_tab_font", _STYLE_DEFAULTS["ex_tab_font"])))
        self.ex_tab_font.currentFontChanged.connect(
            lambda f: self._on_field_changed("ex_tab_font", f.family()))
        section.add(FieldRow("Font", self.ex_tab_font, "Font family for page tab buttons."))

        self.ex_tab_font_style = QComboBox()
        self.ex_tab_font_style.addItems(["Normal", "Bold", "Italic", "Bold Italic"])
        self.ex_tab_font_style.setCurrentText(str(self.bridge.get(
            "ex_tab_font_style", _STYLE_DEFAULTS["ex_tab_font_style"]) or "Bold"))
        self.ex_tab_font_style.currentTextChanged.connect(
            lambda v: self._on_field_changed("ex_tab_font_style", v))
        section.add(FieldRow("Style", self.ex_tab_font_style, "Font weight and slant for page tabs."))

        self.ex_tab_size = QSpinBox()
        self.ex_tab_size.setRange(8, 28)
        self.ex_tab_size.setValue(int(self.bridge.get("ex_tab_size", _STYLE_DEFAULTS["ex_tab_size"]) or 13))
        self.ex_tab_size.valueChanged.connect(
            lambda v: self._on_field_changed("ex_tab_size", v))
        section.add(FieldRow("Size", self.ex_tab_size, "Font size for page tab buttons (px)."))

        self.ex_tab_width = QSpinBox()
        self.ex_tab_width.setRange(0, 320)
        self.ex_tab_width.setSingleStep(8)
        self.ex_tab_width.setSpecialValueText("Auto")
        self.ex_tab_width.setSuffix(" px")
        self.ex_tab_width.setValue(int(self.bridge.get("ex_tab_width", _STYLE_DEFAULTS["ex_tab_width"]) or 0))
        self.ex_tab_width.valueChanged.connect(
            lambda v: self._on_field_changed("ex_tab_width", v, continuous=True))
        section.add(FieldRow(
            "Button width", self.ex_tab_width,
            "Fixed button width in pixels (or drag the bottom-right corner of any tab). Set to Auto to fit text."))

        self.ex_tab_height = QSpinBox()
        self.ex_tab_height.setRange(0, 200)
        self.ex_tab_height.setSingleStep(4)
        self.ex_tab_height.setSpecialValueText("Auto")
        self.ex_tab_height.setSuffix(" px")
        self.ex_tab_height.setValue(int(self.bridge.get("ex_tab_height", _STYLE_DEFAULTS["ex_tab_height"]) or 0))
        self.ex_tab_height.valueChanged.connect(
            lambda v: self._on_field_changed("ex_tab_height", v, continuous=True))
        section.add(FieldRow(
            "Button height", self.ex_tab_height,
            "Fixed button height in pixels (or drag the bottom-right corner to form a square or rectangle)."))

        self.ex_tab_align = self._make_align_combo("ex_tab_align")
        section.add(FieldRow(
            "Text align", self.ex_tab_align,
            "Horizontal text alignment inside each page tab button (Left, Center, Right)."))

        self.ex_tab_valign = QComboBox()
        for label, key in (("Top", "top"), ("Middle", "middle"), ("Bottom", "bottom")):
            self.ex_tab_valign.addItem(label, key)
        cur_va = str(self.bridge.get("ex_tab_valign", _STYLE_DEFAULTS["ex_tab_valign"]) or "middle").lower()
        va_idx = self.ex_tab_valign.findData(cur_va)
        self.ex_tab_valign.setCurrentIndex(va_idx if va_idx >= 0 else 1)
        self.ex_tab_valign.currentIndexChanged.connect(
            lambda _i: self._on_field_changed("ex_tab_valign", self.ex_tab_valign.currentData()))
        section.add(FieldRow(
            "Vertical align", self.ex_tab_valign,
            "Vertical text placement inside each page tab button (Top, Middle, Bottom)."))

        section.add(FieldRow(
            "Inactive text", self._make_color_field("ex_tab_text"),
            "Text color of unselected (inactive) page tabs."))
        section.add(FieldRow(
            "Active text", self._make_color_field("ex_tab_active_text"),
            "Text color of the currently selected (active) page tab."))
        section.add(FieldRow(
            "Active fill", self._make_color_field("ex_tab_active_bg"),
            "Solid fill of the active tab when no background image/GIF is set. "
            "When a background image/GIF is active, this color highlights the active border & glow instead."))

        tab_img_row = QWidget()
        tab_img_l = QHBoxLayout(tab_img_row)
        tab_img_l.setContentsMargins(0, 0, 0, 0)
        tab_img_l.setSpacing(6)
        self.btn_tab_image = QPushButton("Choose image...")
        self.btn_tab_image.setProperty("kind", "ghost")
        self.btn_tab_image.setToolTip(
            "Choose a background image or animated GIF for page tab buttons.\n"
            "Double-click any tab and enter a single space (' ') for a textless image button.")
        self.btn_tab_image.clicked.connect(self._on_choose_tab_image)
        tab_img_l.addWidget(self.btn_tab_image)
        self.btn_tab_image_clear = QPushButton("Clear")
        self.btn_tab_image_clear.setProperty("kind", "ghost")
        self.btn_tab_image_clear.clicked.connect(self._on_clear_tab_image)
        tab_img_l.addWidget(self.btn_tab_image_clear)
        self.lbl_tab_image = QLabel("No image")
        self.lbl_tab_image.setProperty("class", "faint")
        self.lbl_tab_image.setWordWrap(False)
        self.lbl_tab_image.setMinimumWidth(0)
        self.lbl_tab_image.setStyleSheet("font-size: 11px;")
        tab_img_l.addWidget(self.lbl_tab_image, stretch=1)
        section.add(FieldRow(
            "Background", tab_img_row,
            "Background image or GIF embedded inside each exported page tab button."))

        self.ex_tab_image_opacity = QSpinBox()
        self.ex_tab_image_opacity.setRange(0, 100)
        self.ex_tab_image_opacity.setSuffix(" %")
        self.ex_tab_image_opacity.setValue(int(self.bridge.get(
            "ex_tab_image_opacity", _STYLE_DEFAULTS["ex_tab_image_opacity"]) or 45))
        self.ex_tab_image_opacity.valueChanged.connect(
            lambda v: self._on_field_changed("ex_tab_image_opacity", v, continuous=True))
        section.add(FieldRow(
            "Image opacity", self.ex_tab_image_opacity,
            "Opacity of the page tab background image or GIF (0% = hidden, 100% = full)."))

        self._refresh_tab_image_label()
        return section

    def _active_page_show_title(self) -> bool:
        """Whether the currently active page displays its title card."""
        state = self._page_state()
        active = str(state.get("active") or "")
        for pg in (state.get("pages") or []):
            if str(pg.get("id")) == active:
                return bool(pg.get("show_title", True))
        return True

    def _sync_page_title_toggle(self) -> None:
        """Reflect the active page's show_title flag in the Title Typography checkbox."""
        chk = getattr(self, "ex_page_show_title", None)
        if chk is None:
            return
        prev = getattr(self, "_syncing_widgets", False)
        self._syncing_widgets = True
        try:
            chk.setChecked(self._active_page_show_title())
        finally:
            self._syncing_widgets = prev

    def _on_toggle_page_show_title(self, checked: bool) -> None:
        """Show or hide the title card on the active page only."""
        if getattr(self, "_syncing_widgets", False):
            return
        state = self._page_state()
        active = str(state.get("active") or "")
        pages = []
        for pg in (state.get("pages") or []):
            entry = dict(pg)
            if str(entry.get("id")) == active:
                if checked:
                    entry.pop("show_title", None)
                else:
                    entry["show_title"] = False
            pages.append(entry)
        self.bridge.set("pages", pages)
        self._schedule_regen()

    def _refresh_title_image_label(self) -> None:
        """Sync the inline Title Typography background image label and opacity."""
        lbl = getattr(self, "lbl_title_image", None)
        if lbl is None:
            return
        has_img = bool(self.bridge.get("ex_title_image", ""))
        name = str(self.bridge.get("ex_title_image_name", "") or "").strip()
        if not has_img:
            lbl.setText("No image")
            lbl.setToolTip("")
        elif name:
            try:
                short = Path(name).name or "image"
            except (TypeError, ValueError):
                short = "image"
            lbl.setToolTip(short)
            lbl.setText(short if len(short) <= 16 else short[:13] + "…")
        else:
            lbl.setText("image")
            lbl.setToolTip("")
        spin = getattr(self, "ex_title_img_opacity", None)
        if spin is not None:
            spin.setEnabled(has_img)
            btn_clr = getattr(self, "btn_title_image_clear", None)
            if btn_clr is not None:
                btn_clr.setEnabled(has_img)

    def _on_choose_title_image(self) -> None:
        """Choose a background image or GIF for the title card."""
        from desktop.widgets.image_file_dialog import pick_image_file
        path = pick_image_file(
            self, "Choose a title card background image", str(Path.home()),
            self._BG_FILTER)
        if not path:
            return
        uri = self._image_to_data_uri(path)
        if not uri:
            QMessageBox.warning(
                self, "Title Card Background Image",
                "That file could not be used.\n\n"
                f"Images up to {self._MAX_BG_IMAGE_BYTES // (1024 * 1024)} MB "
                "are embedded into the report so the exported file keeps the picture.")
            return
        self.bridge.set("ex_title_image", uri)
        self.bridge.set("ex_title_image_name", str(path))
        self.bridge.set("ex_title_image_fit", "stretch")
        self.bridge.set("ex_card_image", "")
        self.bridge.set("ex_card_image_groups", "")
        self._refresh_title_image_label()
        self._sync_card_image_controls()
        if not self._apply_live_style(("ex_title_image", "ex_title_image_opacity", "ex_title_image_fit")):
            self._schedule_regen()

    def _on_clear_title_image(self) -> None:
        """Remove the title card background image."""
        if not self.bridge.get("ex_title_image", ""):
            return
        self.bridge.set("ex_title_image", "")
        self.bridge.set("ex_title_image_name", "")
        self._refresh_title_image_label()
        self._sync_card_image_controls()
        if not self._apply_live_style(("ex_title_image",)):
            self._schedule_regen()

    def _on_title_image_opacity_changed(self, value: int) -> None:
        """Update title card background image opacity live."""
        if getattr(self, "_syncing_widgets", False):
            return
        self.bridge.set("ex_title_image_opacity", int(value))
        if self.card_image_group.currentData() == "title":
            prev = getattr(self, "_syncing_widgets", False)
            self._syncing_widgets = True
            try:
                self.ex_card_image_opacity.setValue(int(value))
            finally:
                self._syncing_widgets = prev
        if not self._apply_live_style(("ex_title_image_opacity",)):
            self._schedule_regen(continuous=True)

    def _refresh_tab_image_label(self) -> None:
        """Sync the Page Tabs background image label and enable state."""
        lbl = getattr(self, "lbl_tab_image", None)
        if lbl is None:
            return
        has_img = bool(self.bridge.get("ex_tab_image", ""))
        name = str(self.bridge.get("ex_tab_image_name", "") or "").strip()
        if not has_img:
            lbl.setText("No image")
        elif name:
            try:
                lbl.setText(Path(name).name or "image")
            except (TypeError, ValueError):
                lbl.setText("image")
        else:
            lbl.setText("image")
        spin = getattr(self, "ex_tab_image_opacity", None)
        if spin is not None:
            spin.setEnabled(has_img)
        btn_clr = getattr(self, "btn_tab_image_clear", None)
        if btn_clr is not None:
            btn_clr.setEnabled(has_img)

    def _on_choose_tab_image(self) -> None:
        """Choose a background image or GIF for page tab buttons."""
        from desktop.widgets.image_file_dialog import pick_image_file
        path = pick_image_file(
            self, "Choose a page tab background image or GIF", str(Path.home()),
            self._BG_FILTER)
        if not path:
            return
        uri = self._image_to_data_uri(path)
        if not uri:
            QMessageBox.warning(
                self, "Page Tab Background Image",
                "That file could not be used.\n\n"
                f"Images up to {self._MAX_BG_IMAGE_BYTES // (1024 * 1024)} MB "
                "are embedded into the exported HTML dashboard.")
            return
        self.bridge.set("ex_tab_image", uri)
        self.bridge.set("ex_tab_image_name", str(path))
        self._refresh_tab_image_label()
        self._sync_tab_accent()

    def _on_clear_tab_image(self) -> None:
        """Clear the page tab background image."""
        if not self.bridge.get("ex_tab_image", ""):
            return
        self.bridge.set("ex_tab_image", "")
        self.bridge.set("ex_tab_image_name", "")
        self._refresh_tab_image_label()
        self._sync_tab_accent()

    def _on_tab_resized(self, width: int, height: int) -> None:
        """Persist manual drag-resize dimensions from the desktop page tab strip."""
        w = max(48, min(320, int(width)))
        h = max(28, min(200, int(height)))
        self.bridge.set("ex_tab_width", w)
        self.bridge.set("ex_tab_height", h)
        prev = getattr(self, "_syncing_widgets", False)
        self._syncing_widgets = True
        try:
            if getattr(self, "ex_tab_width", None) is not None:
                self.ex_tab_width.setValue(w)
            if getattr(self, "ex_tab_height", None) is not None:
                self.ex_tab_height.setValue(h)
        finally:
            self._syncing_widgets = prev
        self._sync_tab_accent()

    def _sync_tab_bar_placement(self, preview: Optional[bool] = None) -> None:
        """Move and align the desktop page tab strip to match ex_tab_position
        (Top/Bottom x Left/Center/Right) so Preview and Edit show the real export layout."""
        layout = getattr(self, "_right_layout", None)
        strip = getattr(self, "page_tabs", None)
        canvas = getattr(self, "report_canvas", None)
        if layout is None or strip is None or canvas is None:
            return
        is_preview = bool(self.btn_mode.isChecked()) if preview is None else bool(preview)
        pos = str(self.bridge.get("ex_tab_position", _STYLE_DEFAULTS["ex_tab_position"]) or "top-left").strip().lower()
        if pos == "top":
            pos = "top-left"
        elif pos == "bottom":
            pos = "bottom-left"
        vpos = pos.split("-", 1)[0] if "-" in pos else "top"
        strip.set_position(pos, preview=is_preview)
        cur_idx = layout.indexOf(strip)
        target_idx = 1 if vpos == "bottom" else 0
        if cur_idx != target_idx:
            layout.removeWidget(strip)
            layout.insertWidget(target_idx, strip)

    def _sync_style_widgets_from_bridge(self) -> None:
        """Update every style-panel widget's displayed value to match
        current bridge state. Needed after loading a saved session --
        the left panel's widgets are built once at page construction,
        reading bridge.get(key, default) at THAT moment only; writing
        new values into the bridge later (e.g. from a loaded session)
        doesn't retroactively update an already-constructed QComboBox's
        displayed text or a color swatch's background.

        Without this the panel would visibly contradict the board it controls:
        the report would correctly show a saved purple theme while the swatches
        still showed the previous session's colours.
        """
        style = self._current_style_dict()
        # Every write below fires the widget's change signal, and each of those
        # is wired to ``_on_field_changed`` -- so without this guard the sync
        # writes the bridge back from the widgets and marks unrelated fields
        # dirty. That is how loading a session used to half-revert a theme.
        self._syncing_widgets = True
        try:
            self._sync_widgets_from_style(style)
        finally:
            self._syncing_widgets = False

    def _sync_widgets_from_style(self, style: dict) -> None:
        """Write *style* into the panel widgets. Assumes the sync guard is set."""
        for key, swatch in self._color_swatches.items():
            color = style.get(key, _STYLE_DEFAULTS.get(key, "#000000"))
            swatch.setStyleSheet(
                f"background:{color}; border:1px solid palette(mid); border-radius:4px;"
                if str(color or "").strip() else
                ("background: palette(window); border:1px solid palette(mid); "
                 "border-radius:4px;")
            )

        # ex_density / ex_radius / ex_chart_h / ex_width have no widget any
        # more (the Layout section is gone), so there is nothing to push their
        # loaded values into. They are still carried in the style dict and
        # still reach the exporter, so a saved session keeps whatever it was
        # saved with. ex_meta DOES have a widget now -- the Dashboard Info
        # timestamp tick -- so it is synced like every other checkbox.
        w = getattr(self, "chk_timestamp", None)
        if w is not None:
            w.setChecked(bool(style.get("ex_timestamp",
                                        _STYLE_DEFAULTS.get("ex_timestamp", False))))
        for attr, key in (
            ("ex_kpi_val_size", "ex_kpi_val_size"),
            ("ex_kpi_label_size", "ex_kpi_label_size"),
            ("ex_kpi_gap", "ex_kpi_gap"),
            ("ex_kpi_pad", "ex_kpi_pad"),
        ):
            w_spin = getattr(self, attr, None)
            if w_spin is not None:
                w_spin.setValue(int(style.get(key, _STYLE_DEFAULTS[key])))
        w_upper = getattr(self, "ex_kpi_label_upper", None)
        if w_upper is not None:
            w_upper.setChecked(bool(style.get(
                "ex_kpi_label_upper", _STYLE_DEFAULTS["ex_kpi_label_upper"])))
        _align_text = lambda key: str(style.get(
            key, _STYLE_DEFAULTS[key]) or "left").strip().lower().capitalize()
        for attr, key in (
            ("ex_kpi_val_align", "ex_kpi_val_align"),
            ("ex_kpi_label_align", "ex_kpi_label_align"),
        ):
            w_al = getattr(self, attr, None)
            if w_al is not None:
                txt = _align_text(key)
                w_al.setCurrentText(txt if txt in ("Left", "Center", "Right") else "Left")
        self.ex_bg_image_opacity.setValue(int(style.get(
            "ex_bg_image_opacity",
            _STYLE_DEFAULTS["ex_bg_image_opacity"]) or 0))
        blend_index = {"normal": 0, "multiply": 1, "screen": 2, "overlay": 3,
                       "soft-light": 4, "luminosity": 5, "darken": 6,
                       "lighten": 7}.get(
                           str(style.get("ex_bg_blend", "normal") or "normal"),
                           0)
        self.ex_bg_blend.setCurrentIndex(blend_index)
        self._refresh_bg_image_label()

        # Per-card image controls read from the current card type; switching
        # types updates these controls without writing values back to state.
        self._sync_card_image_controls()

        for prefix in ("ex_title", "ex_notes"):
            font_widget = getattr(self, f"{prefix}_font", None)
            if font_widget is not None:
                font_widget.setCurrentFont(QFont(style.get(f"{prefix}_font", "Inter")))
            style_widget = getattr(self, f"{prefix}_style", None)
            if style_widget is not None:
                style_widget.setCurrentText(style.get(f"{prefix}_style", "Normal"))
            size_widget = getattr(self, f"{prefix}_size", None)
            if size_widget is not None:
                # Fall back to _STYLE_DEFAULTS, not a literal: this hard-coded
                # 16 made the panel show 16 while the report used 28, so the
                # control visibly disagreed with the thing it controls.
                size_widget.setValue(int(style.get(
                    f"{prefix}_size", _STYLE_DEFAULTS[f"{prefix}_size"])))

        chk_t_trans = getattr(self, "chk_title_bg_transparent", None)
        if chk_t_trans is not None:
            chk_t_trans.setChecked(bool(style.get(
                "ex_title_bg_transparent",
                _STYLE_DEFAULTS["ex_title_bg_transparent"])))
        w_not_op = getattr(self, "ex_not_bg_opacity", None)
        if w_not_op is not None:
            _raw_op = style.get("ex_not_bg_opacity")
            _val_op = (
                int(_STYLE_DEFAULTS.get("ex_not_bg_opacity", 100))
                if _raw_op is None
                else max(0, min(100, int(_raw_op)))
            )
            w_not_op.setValue(_val_op)
        for attr, key in (("ex_title_gap", "ex_title_gap"),
                          ("ex_title_pad", "ex_title_pad")):
            w = getattr(self, attr, None)
            if w is not None:
                w.setValue(int(style.get(key, _STYLE_DEFAULTS[key])))

        # Slicer typography sizes (the colour halves are swatches in
        # _color_swatches and synced with the rest above).
        for attr, key in (("ex_slicer_label_size", "ex_slicer_label_size"),
                          ("ex_slicer_value_size", "ex_slicer_value_size")):
            w = getattr(self, attr, None)
            if w is not None:
                w.setValue(int(style.get(key, _STYLE_DEFAULTS.get(key, 13)) or 13))

        # Title Typography inline image opacity & label + per-page visibility
        w_ti = getattr(self, "ex_title_img_opacity", None)
        if w_ti is not None:
            w_ti.setValue(int(style.get("ex_title_image_opacity", _STYLE_DEFAULTS["ex_title_image_opacity"]) or 0))
        self._refresh_title_image_label()
        self._sync_page_title_toggle()

        # Page Tabs widgets
        w_tp = getattr(self, "ex_tab_position", None)
        if w_tp is not None:
            cur_p = str(style.get("ex_tab_position", _STYLE_DEFAULTS["ex_tab_position"]) or "top-left").lower()
            if cur_p == "top":
                cur_p = "top-left"
            elif cur_p == "bottom":
                cur_p = "bottom-left"
            p_i = w_tp.findData(cur_p)
            w_tp.setCurrentIndex(p_i if p_i >= 0 else 0)
        w_ts = getattr(self, "ex_tab_style", None)
        if w_ts is not None:
            s_i = w_ts.findData(str(style.get("ex_tab_style", _STYLE_DEFAULTS["ex_tab_style"]) or "pills").lower())
            w_ts.setCurrentIndex(s_i if s_i >= 0 else 0)
        w_tf = getattr(self, "ex_tab_font", None)
        if w_tf is not None:
            w_tf.setCurrentFont(QFont(style.get("ex_tab_font", _STYLE_DEFAULTS["ex_tab_font"])))
        w_tfs = getattr(self, "ex_tab_font_style", None)
        if w_tfs is not None:
            w_tfs.setCurrentText(str(style.get("ex_tab_font_style", _STYLE_DEFAULTS["ex_tab_font_style"]) or "Bold"))
        w_tsz = getattr(self, "ex_tab_size", None)
        if w_tsz is not None:
            w_tsz.setValue(int(style.get("ex_tab_size", _STYLE_DEFAULTS["ex_tab_size"]) or 13))
        w_tal = getattr(self, "ex_tab_align", None)
        if w_tal is not None:
            _ta = str(style.get("ex_tab_align", _STYLE_DEFAULTS["ex_tab_align"]) or "center").strip().lower().capitalize()
            w_tal.setCurrentText(_ta if _ta in ("Left", "Center", "Right") else "Center")
        w_tw = getattr(self, "ex_tab_width", None)
        if w_tw is not None:
            w_tw.setValue(int(style.get("ex_tab_width", _STYLE_DEFAULTS["ex_tab_width"]) or 0))
        w_th = getattr(self, "ex_tab_height", None)
        if w_th is not None:
            w_th.setValue(int(style.get("ex_tab_height", _STYLE_DEFAULTS["ex_tab_height"]) or 0))
        w_tva = getattr(self, "ex_tab_valign", None)
        if w_tva is not None:
            va_i = w_tva.findData(str(style.get("ex_tab_valign", _STYLE_DEFAULTS["ex_tab_valign"]) or "middle").lower())
            w_tva.setCurrentIndex(va_i if va_i >= 0 else 1)
        w_to = getattr(self, "ex_tab_image_opacity", None)
        if w_to is not None:
            w_to.setValue(int(style.get("ex_tab_image_opacity", _STYLE_DEFAULTS["ex_tab_image_opacity"]) or 45))
        self._refresh_tab_image_label()
        self._sync_tab_accent()
        self._sync_tab_bar_placement()

    def _make_align_combo(self, key: str) -> QComboBox:
        """Left/Center/Right combo writing a lowercase value to the bridge.

        Shared by the KPI section (value and label, styled independently)
        and the Title Typography group. The stored value is lowercase; the
        visible item is capitalised; unknown stored values fall back to
        Left so a hand-edited session cannot blank the board.
        """
        combo = QComboBox()
        combo.addItems(["Left", "Center", "Right"])
        default = _STYLE_DEFAULTS.get(key, "left")
        current = str(self.bridge.get(key, default) or "left").strip().lower()
        if current not in ("left", "center", "right"):
            current = "left"
        combo.setCurrentText(current.capitalize())
        combo.currentTextChanged.connect(
            lambda v, k=key: self._on_field_changed(k, str(v).lower()))
        return combo

    def _make_color_field(self, key: str) -> QWidget:
        """One reusable color-picker row: a clickable swatch that opens
        QColorDialog and writes straight into the bridge, then re-applies
        live styling -- shared by every one of the 8 color keys instead of
        writing near-identical blocks for each."""
        default = _STYLE_DEFAULTS.get(key, "#000000")
        current = self.bridge.get(key, default)

        def _sheet(colour: str) -> str:
            # A key may legitimately hold "" -- "no colour chosen, follow the
            # theme" (the KPI value colour is exactly that). Writing
            # "background:;" into a stylesheet leaves Qt painting the button in
            # whatever the app theme happens to be, which reads as a colour the
            # user never picked, so an unset swatch is drawn hatched instead.
            if not str(colour or "").strip():
                return ("background: palette(window); border:1px solid "
                        "palette(mid); border-radius:4px;")
            return (f"background:{colour}; border:1px solid palette(mid); "
                    "border-radius:4px;")

        swatch = QPushButton()
        swatch.setFixedSize(32, 22)
        swatch.setCursor(Qt.PointingHandCursor)
        swatch.setStyleSheet(_sheet(current))
        if not str(current or "").strip():
            swatch.setToolTip("Not set: this follows the theme accent colour.")

        def pick():
            live = str(self._current_style_dict().get(key) or current or "#000000")
            color = QColorDialog.getColor(QColor(live), self)
            if color.isValid():
                hexval = color.name()
                swatch.setStyleSheet(_sheet(hexval))
                swatch.setToolTip("")
                self._on_field_changed(key, hexval)

        swatch.clicked.connect(pick)
        self._color_swatches[key] = swatch
        return swatch

    @staticmethod
    def _input_style() -> str:
        """Perform input style."""
        return _theme_mod.input_style()

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        """Connect signals."""
        self.btn_export.clicked.connect(self._on_export)
        self.btn_tidy.clicked.connect(self._on_tidy_layout)
        self.btn_export_png.clicked.connect(self._on_export_png)
        self.btn_export_pdf.clicked.connect(self._on_export_pdf)
        self.btn_save.clicked.connect(self._on_save)
        self.bridge.charts_changed.connect(self._on_charts_changed)
        df_sig = getattr(self.bridge, "df_changed", None)
        if df_sig is not None:
            df_sig.connect(self._on_df_changed)
        dm_sig = getattr(self.bridge, "data_model_changed", None)
        if dm_sig is not None:
            dm_sig.connect(self._on_data_model_changed)
        self.bridge.theme_changed.connect(self._on_theme_changed)
        # Slicers can be added from the ANALYSIS page (the per-chart ⊞ button
        # writes through the bridge), and this board is a different page:
        # without listening here, that slicer would only surface on the next
        # unrelated rebuild.
        self.bridge.state_changed.connect(self._on_bridge_state_changed)

        # The three "Dashboard Info" fields are read by _export_inputs, and
        # _export_inputs is only ever CALLED from a rebuild -- so with nothing
        # connected here, typing a title changed nothing on the board until some
        # other control happened to trigger a rebuild. That is the "the title is
        # not changing" report, and it applies to the session name and the
        # orientation exactly as much as to the title.
        #
        # Debounced like every other control, and on the SLOW timer because a
        # text field streams a value per keystroke.
        self.dash_title.textChanged.connect(self._on_report_field_changed)
        self.session_name.textChanged.connect(self._on_report_field_changed)
        self.layout_mode.currentTextChanged.connect(
            self._on_report_field_changed)

    def _on_report_field_changed(self, *_args) -> None:
        """Apply a title immediately; rebuild only for page orientation."""
        if getattr(self, "_syncing_widgets", False):
            return
        if self.sender() in (self.dash_title, self.session_name) and \
                self.report_canvas.is_ready():
            raw_title = self.dash_title.text()
            fallback_title = self.session_name.text().strip() or "Lytrize Report"
            if raw_title == "":
                doc_title = fallback_title
                card_title = fallback_title
            elif raw_title.strip() == "":
                doc_title = fallback_title
                card_title = "\u00a0"
            else:
                doc_title = raw_title
                card_title = raw_title
            encoded_doc = json.dumps(doc_title, ensure_ascii=False)
            encoded_card = json.dumps(card_title, ensure_ascii=False)
            self.report_canvas.run_js(
                "(function(dt,ct){document.title=dt;"
                "document.querySelectorAll('.title-card .text-object').forEach("
                "function(el){el.textContent=ct;});})(%s,%s);" % (encoded_doc, encoded_card))
            return
        self._schedule_regen(continuous=True)

    def _on_theme_changed(self, mode: str) -> None:
        """Handle a dark<->light switch.

        An UNSTYLED board follows the app theme: the export defaults resolve
        against the current mode, so switching re-paints the canvas and card
        chrome to the matching light/dark palette. Keys the user set
        explicitly are stored on the bridge and are re-applied unchanged, so
        a deliberate colour scheme survives the switch exactly as chosen.
        """
        try:
            self._apply_live_style(_LIVE_STYLE_KEYS - _LIVE_STYLE_IMAGE_KEYS)
        except Exception:
            log.debug("theme-change live style failed", exc_info=True)
        try:
            self._sync_style_widgets_from_bridge()
        except Exception:
            log.debug("style widget sync failed", exc_info=True)
        try:
            self._sync_tab_accent()
        except Exception:
            log.debug("tab accent sync failed", exc_info=True)

    def _on_df_changed(self, _df=None) -> None:
        """Invalidate cached payload column tracking when the dataset changes."""
        self._cancel_worker(getattr(self, "_inputs_worker", None))
        self._cancel_worker(getattr(self, "_preview_worker", None))
        self._cancel_worker(getattr(self, "_pushdown_worker", None))
        for pw in list(getattr(self, "_payload_col_workers", []) or []):
            self._cancel_worker(pw)
        self._pending_snap = None
        self._last_inputs_payload = None
        self._last_render_context = None
        self._last_board_context = None
        self._row_count_cache = None
        self._pushdown_mode = False
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._rendered_payload_cols = frozenset()
        self._inflight_payload_cols = set()
        self._update_cloud_sync_button()
        if self.isVisible():
            self._schedule_regen()
        else:
            self._needs_refresh = True

    def _on_data_model_changed(self, _model=None) -> None:
        """Refresh dashboard visuals when the RelationshipModel or derived tables change."""
        self._last_inputs_payload = None
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._rendered_payload_cols = frozenset()
        self._update_cloud_sync_button()
        if self.isVisible():
            self._schedule_regen()
        else:
            self._needs_refresh = True

    # -- Style controls -------------------------------------------------

    def _current_style_dict(self) -> dict:
        """Current values for the 23 style keys.

        One dict, used by the panel, the live canvas AND the exported file.
        There used to be a separate theme-following dict for the board; with
        the canvas rendering the real report that split is impossible to
        maintain honestly, and having it is precisely why the board and the
        file disagreed.
        """
        return {key: self.bridge.get(key, default)
                for key, default in _STYLE_DEFAULTS.items()}

    def _export_style_dict(self) -> dict:
        """Style dict handed to the report writer.

        Carries one extra key beyond the 23 style keys: ``ex_preset``, the name
        of the quick theme in effect. It is not a colour and the report writer
        ignores it -- it is stored purely so re-opening the session can re-mark
        the right swatch in the theme gallery.
        """
        out = self._current_style_dict()
        out["ex_preset"] = str(self.bridge.get("ex_preset", "") or "")
        # Per-card note overrides: {chart_uid: {background_mode, bg, border,
        # color, size, font, style}}. Stored as ONE style key so it travels with
        # the session blob exactly like the global note settings, and applied
        # after them by uid -- which is what makes "style THIS chart's note"
        # possible at all.
        note_styles = self.bridge.get("ex_chart_note_styles", {}) or {}
        if isinstance(note_styles, dict) and note_styles:
            out["chart_note_styles"] = {str(k): dict(v or {})
                                        for k, v in note_styles.items()
                                        if isinstance(v, dict)}
        for img_name_key in ("ex_bg_image_name", "ex_chart_image_name",
                             "ex_kpi_image_name", "ex_title_image_name",
                             "ex_tab_image_name"):
            val = self.bridge.get(img_name_key, "")
            if val:
                out[img_name_key] = str(val)
        return out

    def _on_field_changed(self, key: str, value, *, continuous: bool = False) -> None:
        """Any style control (colour, font, size, checkbox...) calls this.

        Writes the bridge and asks for a rebuild. There is no per-setting wiring
        to the board any more: density, corner radius, chart height, page width,
        show-metadata and both typography groups already reach the report, and
        the report is what the canvas shows.

        ``continuous=True`` for controls that stream values while the pointer is
        still down (spin boxes, sliders), which take the longer debounce.
        """
        if getattr(self, "_syncing_widgets", False):
            return
        self.bridge.set(key, value)
        if key == "ex_accent" or key.startswith("ex_tab_"):
            self._sync_tab_accent()
            if key == "ex_tab_position":
                self._sync_tab_bar_placement()
            if key.startswith("ex_tab_"):
                return
        if key in _LIVE_STYLE_KEYS and self._apply_live_style((key,)):
            return
        self._schedule_regen(continuous=continuous)

    def _apply_live_style(self, changed_keys=None) -> bool:
        """Patch visual settings into the loaded report without a page reload."""
        if not self.report_canvas.is_ready():
            return False
        changed_list = list(
            _LIVE_STYLE_KEYS - _LIVE_STYLE_IMAGE_KEYS
            if changed_keys is None else changed_keys)
        style = self._current_style_dict()
        chart_overrides = style.pop("ex_chart_image_overrides", {}) or {}
        if not isinstance(chart_overrides, dict):
            chart_overrides = {}
        # Live patches carry only small IDs unless a specific chart image was
        # actually edited. Multi-megabyte image URIs stay out of normal style
        # updates.
        style["ex_chart_image_override_ids"] = list(chart_overrides)
        if ("ex_chart_image_overrides" in changed_list or
                "ex_chart_image_override_appearance" in changed_list):
            target = str(self.card_image_target.currentData() or "*")
            style["ex_chart_image_target"] = target
            override = dict(chart_overrides.get(target, {}) or {})
            if "ex_chart_image_override_appearance" in changed_list:
                override.pop("image", None)
                override.pop("image_name", None)
            style["ex_chart_image_override"] = override
        # Embedded images can be several megabytes. Send an image URI to the
        # WebEngine only when that specific image changed; opacity, typography,
        # and palette adjustments should remain tiny DOM patches.
        for prefix in ("ex_chart", "ex_kpi", "ex_title"):
            image_key = f"{prefix}_image"
            if image_key not in changed_list:
                style.pop(image_key, None)
        if "ex_bg_image" not in changed_list:
            style.pop("ex_bg_image", None)
        style.pop("ex_card_image", None)
        payload = json.dumps(style, ensure_ascii=False, separators=(",", ":"))
        changed = json.dumps(changed_list, separators=(",", ":"))
        self.report_canvas.run_js(
            "window.__lytrizeApplyDashboardStyle&&"
            f"window.__lytrizeApplyDashboardStyle({payload},{changed});")
        return True

    def _snapshot_theme_prev_items(self) -> None:
        """Save original per-card KPI/slicer color keys before first Quick Theme."""
        existing = self.bridge.get("ex_theme_prev_items", None)
        if isinstance(existing, dict) and existing:
            return
        color_keys = ("card_bg", "border_color", "label_color", "value_color")
        def _cap_list(items):
            out = []
            for item in (items or []):
                st = item.get("style") if isinstance(item, dict) and isinstance(item.get("style"), dict) else {}
                out.append({k: st.get(k) for k in color_keys if k in st})
            return out
        snap = {
            "kpis": _cap_list(self.bridge.get("kpis", [])),
            "slicers": _cap_list(self.bridge.get("slicers", [])),
            "page_kpis": {
                str(pid): _cap_list(items)
                for pid, items in (self.bridge.get("page_kpis", {}) or {}).items()
            },
            "page_slicers": {
                str(pid): _cap_list(items)
                for pid, items in (self.bridge.get("page_slicers", {}) or {}).items()
            },
        }
        self.bridge.set("ex_theme_prev_items", snap)

    def _sync_items_to_theme(self, name: str) -> None:
        """Apply *name*'s matched colors to all existing KPI & slicer cards."""
        from services.export_service import EXPORT_PRESET_THEMES
        profile = EXPORT_PRESET_THEMES.get(str(name or ""))
        if not profile:
            return
        preset = EXPORT_PRESETS.get(str(name or "")) or {}
        kpi_colors = {
            "card_bg": str(preset.get("ex_kpi") or profile.get("slicer_bg") or ""),
            "border_color": str(preset.get("ex_border") or ""),
            "label_color": str(preset.get("ex_kpi_text_color") or profile["text"]),
            "value_color": str(profile["accent"]),
        }
        slicer_colors = {
            "card_bg": str(profile["slicer_bg"]),
            "border_color": str(profile["slicer_bd"]),
            "label_color": str(profile["slicer_text"]),
            "value_color": str(profile["slicer_text"]),
        }
        def _tint(items, colors):
            out = []
            for item in (items or []):
                if not isinstance(item, dict):
                    out.append(item)
                    continue
                nc = dict(item)
                st = dict(nc.get("style") or {})
                for k, v in colors.items():
                    if v:
                        st[k] = v
                nc["style"] = st
                out.append(nc)
            return out
        from services import page_state as _ps
        active_pid = str(self.bridge.get("active_page") or _ps.DEFAULT_PAGE_ID)
        tinted_kpis = _tint(self.bridge.get("kpis", []), kpi_colors)
        tinted_slicers = _tint(self.bridge.get("slicers", []), slicer_colors)
        self.bridge.set("kpis", tinted_kpis)
        self._write_slicers(tinted_slicers)
        pk = dict(self.bridge.get("page_kpis", {}) or {})
        if isinstance(pk, dict):
            pk[active_pid] = [dict(i) for i in tinted_kpis]
            self.bridge.set("page_kpis", pk)
        ps = dict(self.bridge.get("page_slicers", {}) or {})
        if isinstance(ps, dict):
            ps[active_pid] = [dict(s) for s in tinted_slicers
                              if _ps.slicer_page_id(s) == active_pid]
            self.bridge.set("page_slicers", ps)

    def _restore_theme_prev_items(self) -> None:
        """Restore original per-card KPI/slicer color keys saved before theming."""
        snap = self.bridge.get("ex_theme_prev_items", None)
        if not isinstance(snap, dict) or not snap:
            return
        color_keys = ("card_bg", "border_color", "label_color", "value_color")
        def _restore_list(items, saved_list):
            out = []
            for idx, item in enumerate(items or []):
                if not isinstance(item, dict):
                    out.append(item)
                    continue
                nc = dict(item)
                st = dict(nc.get("style") or {})
                prev = saved_list[idx] if idx < len(saved_list) and isinstance(saved_list[idx], dict) else {}
                for k in color_keys:
                    if k in prev:
                        st[k] = prev[k]
                    else:
                        st.pop(k, None)
                nc["style"] = st
                out.append(nc)
            return out
        self.bridge.set("kpis", _restore_list(self.bridge.get("kpis", []), snap.get("kpis") or []))
        self.bridge.set("slicers", _restore_list(self.bridge.get("slicers", []), snap.get("slicers") or []))
        pk = self.bridge.get("page_kpis", {}) or {}
        if isinstance(pk, dict) and pk:
            spk = snap.get("page_kpis") or {}
            self.bridge.set("page_kpis", {pid: _restore_list(items, spk.get(str(pid)) or []) for pid, items in pk.items()})
        ps = self.bridge.get("page_slicers", {}) or {}
        if isinstance(ps, dict) and ps:
            sps = snap.get("page_slicers") or {}
            self.bridge.set("page_slicers", {pid: _restore_list(items, sps.get(str(pid)) or []) for pid, items in ps.items()})
        self.bridge.set("ex_theme_prev_items", {})

    def _apply_theme_live(self) -> bool:
        """Apply Quick Theme or reset to all canvas elements in one JS frame without reload."""
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready():
            return False
        if getattr(self, "_rendered_uids", None) is None:
            return False
        if self._board_shell_context() != getattr(self, "_last_board_context", None):
            return False

        from services.export_service import EXPORT_PRESET_THEMES, apply_theme_to_chart_model
        from modules.echarts_export import chart_fragments_for_injection
        from modules.report_editor import update_charts_js

        state = self._export_style_dict()
        style = self._current_style_dict()
        for k in ("ex_bg_image", "ex_card_image", "ex_chart_image", "ex_kpi_image", "ex_title_image", "ex_chart_image_overrides"):
            style.pop(k, None)
        chart_overrides = state.get("ex_chart_image_overrides") or {}
        if isinstance(chart_overrides, dict):
            style["ex_chart_image_override_ids"] = list(chart_overrides)
        style["__ly_force_theme"] = True
        changed_list = list(_OVERRIDABLE_COLORS)

        page_charts = self._active_page_charts()
        chart_themes = dict(self.bridge.get("ex_chart_themes", {}) or {})
        uid_profiles: dict[str, dict | None] = {}
        reset_snapshots: dict[str, dict] = {}
        table_charts: list = []

        for c in page_charts:
            if not c or len(c) < 3 or not isinstance(c[2], dict):
                continue
            uid = str(c[0])
            preset_name = chart_themes.get(uid)
            prof = EXPORT_PRESET_THEMES.get(str(preset_name)) if preset_name else None
            if str(c[2].get("chart_type") or "").lower() == "data_table":
                model = apply_theme_to_chart_model(c[2], str(preset_name)) if prof else c[2]
                table_charts.append((uid, c[1], model, *c[3:]))
            else:
                uid_profiles[uid] = prof
                if prof is None:
                    raw_m = c[2]
                    raw_rec = raw_m.get("recipe") if isinstance(raw_m.get("recipe"), dict) else None
                    raw_ser = (raw_m.get("data") or {}).get("series") if isinstance(raw_m.get("data"), dict) else []
                    reset_snapshots[uid] = {
                        "display": dict(raw_m.get("display") or {}),
                        "recipe_typography": dict(raw_rec.get("typography") or {}) if isinstance(raw_rec, dict) and raw_rec.get("typography") is not None else None,
                        "series_styles": [
                            dict(s.get("style") or {}) if isinstance(s, dict) and isinstance(s.get("style"), dict) else None
                            for s in (raw_ser or [])
                        ],
                    }

        table_js = ""
        if table_charts:
            cols = int(self.bridge.get("grid_cols_n", 2) or 2)
            kpis = list(self.bridge.get("kpis", []) or [])
            tile_geom, _ = self._current_geometry(page_charts, kpis, cols)
            notes = {str(c[0]): self.bridge.get_note(str(c[0])) for c in page_charts if c}
            frags = chart_fragments_for_injection(
                table_charts, tile_geom, notes=notes, state=state,
                board_width=1600.0, z_index_base=100)
            if frags is None:
                return False
            table_js = update_charts_js(frags)

        # Cancel any pending full rebuild now that we are updating live
        self._regen_fast.stop()
        self._regen_slow.stop()
        self._cancel_worker(getattr(self, "_inputs_worker", None))
        self._cancel_worker(getattr(self, "_preview_worker", None))

        style_json = json.dumps(style, ensure_ascii=False, separators=(",", ":"))
        changed_json = json.dumps(changed_list, separators=(",", ":"))
        profiles_json = json.dumps(uid_profiles, ensure_ascii=False, separators=(",", ":"))
        resets_json = json.dumps(reset_snapshots, ensure_ascii=False, separators=(",", ":"))
        if table_js:
            canvas.run_js(table_js)
        js = (
            "(function(styleObj, changedArr, profMap, resetMap){\n"
            "  var ok = true;\n"
            "  if(window.__lytrizeApplyDashboardStyle) window.__lytrizeApplyDashboardStyle(styleObj, changedArr);\n"
            "  if(profMap && Object.keys(profMap).length){\n"
            "    if(window.__lytrizeApplyCanvasThemes){\n"
            "      ok = !!window.__lytrizeApplyCanvasThemes(profMap, resetMap);\n"
            "    } else {\n"
            "      ok = false;\n"
            "    }\n"
            "  }\n"
            "  return ok;\n"
            "})(" + style_json + "," + changed_json + "," + profiles_json + "," + resets_json + ");"
        )
        def _on_live_theme_done(result) -> None:
            if result is False:
                self._schedule_regen(immediate=True)
        canvas.run_js(js, _on_live_theme_done)

        self._rendered_fig_sigs = {
            str(c[0]): self._chart_sig(c, state) for c in page_charts if c and c[0]
        }
        return True

    def _on_preset_selected(self, name: str) -> None:
        """Apply one of the quick themes across the whole board.

        Stamps every currently existing chart UID in ``ex_chart_themes`` (non-
        destructive canvas-only override so Visual Lab keeps manual colours) and
        syncs all existing KPI and slicer cards to the preset profile. Newly
        added charts or charts later edited in Visual Lab keep their manual
        colours until a Quick Theme is clicked again.
        """
        self._snapshot_theme_prev_items()
        merged = apply_preset(self._current_style_dict(), name)
        for key in _OVERRIDABLE_COLORS:
            value = merged.get(key)
            if value is not None:
                self.bridge.set(key, value)
        # Stamp every currently present chart UID (one-shot canvas theme sync).
        themes = dict(self.bridge.get("ex_chart_themes", {}) or {})
        for c in (self.bridge.get("charts", []) or []):
            if c and len(c) >= 1:
                themes[str(c[0])] = str(name)
        self.bridge.set("ex_chart_themes", themes)
        self._sync_items_to_theme(name)
        self._sync_tab_accent()
        self.bridge.set("ex_preset", str(name))
        self._sync_style_widgets_from_bridge()
        self.preset_gallery.select(name)
        if not self._apply_theme_live():
            self._schedule_regen(immediate=True)

    def _on_reset_style(self) -> None:
        """Drop every colour override and return to the built-in report palette.

        Confirmed first, because it discards a whole hand-picked colour scheme
        and there is no undo.
        """
        confirm = QMessageBox.question(
            self, "Reset styling",
            "Clear every colour override and return to the default report "
            "colours?\n\nLayout settings (density, sizes, fonts) are kept.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if confirm != QMessageBox.Yes:
            return
        for key in _OVERRIDABLE_COLORS:
            self.bridge.set(key, _STYLE_DEFAULTS.get(key, ""))
        self.bridge.set("ex_chart_themes", {})
        self._restore_theme_prev_items()
        self._sync_tab_accent()
        # The background image goes too, and deliberately: "Reset to defaults"
        # that leaves a picture behind is not a reset, and the image is the one
        # setting whose presence the user is least likely to notice afterwards.
        self.bridge.set("ex_bg_image", "")
        self.bridge.set("ex_bg_image_name", "")
        # The card picture goes for the same reason: a picture left behind by a
        # "reset" is exactly the kind of thing the user does not notice.
        self.bridge.set("ex_card_image", "")
        self.bridge.set("ex_card_image_name", "")
        self.bridge.set("ex_card_image_groups", "")
        for _group, _label, prefix in self._CARD_IMAGE_GROUPS:
            self.bridge.set(f"{prefix}_image", "")
            self.bridge.set(f"{prefix}_image_name", "")
            self.bridge.set(f"{prefix}_image_opacity",
                            _STYLE_DEFAULTS[f"{prefix}_image_opacity"])
            self.bridge.set(f"{prefix}_blend", _STYLE_DEFAULTS[f"{prefix}_blend"])
            self.bridge.set(f"{prefix}_image_fit", _STYLE_DEFAULTS[f"{prefix}_image_fit"])
            self.bridge.set(f"{prefix}_image_position",
                            _STYLE_DEFAULTS[f"{prefix}_image_position"])
        self.bridge.set("ex_chart_image_overrides", {})
        self.bridge.set("ex_preset", "")
        self._sync_style_widgets_from_bridge()
        self.preset_gallery.clear()
        if not self._apply_theme_live():
            self._schedule_regen(immediate=True)


    # -- Live canvas: regeneration ---------------------------------------
    # Every control funnels through here. There is deliberately no per-setting
    # call into the board any more: the board IS the report, and the report
    # already reads all of these keys.

    def _schedule_regen(self, *, continuous: bool = False, immediate: bool = False) -> None:
        """Ask for a rebuild after a short quiet period (or immediately when requested)."""
        fast, slow = self._regen_fast, self._regen_slow
        fast.stop()
        slow.stop()
        if immediate:
            fast.start(0)
        else:
            (slow if continuous else fast).start()

    # -- Multi-page (item 2) --------------------------------------------------

    def _page_state(self) -> dict:
        """Assemble the current page state from the bridge + persisted maps.

        The active page's slices are always rebuilt from live bridge keys, so
        the persisted maps can never drift from what is on screen.
        """
        try:
            from services import page_state
            return page_state.assemble_from_bridge(self.bridge.get)
        except Exception as exc:
            log.debug("page state assembly failed: %s", exc)
            from services import page_state
            return page_state.normalize_page_state(None)

    @staticmethod
    def _split_geometry_blob(blob) -> tuple:
        """Split a merged free-canvas blob into chart/KPI/slicer maps.

        The merged blob is what the bridge persists under ``tile_geometry``:
        chart uids + ``__title__`` are the chart map, bare digit keys are
        page-local KPI indices, ``slicer:<i>`` keys the page-local slicer
        indices (combined global+local space), ``_mode_free`` is dropped.
        """
        tile, kpi, slicer = {}, {}, {}
        for key, value in (blob or {}).items():
            key = str(key)
            if key == _MODE_KEY:
                continue
            if key.startswith("slicer:"):
                slicer[key[len("slicer:"):]] = value
            elif key.isdigit():
                kpi[key] = value
            else:
                tile[key] = value
        return tile, kpi, slicer

    def _enriched_slicer_defs(self, slicers: list) -> list:
        """Supply real slider bounds / value lists for the given slicers.

        Factored out of ``_export_inputs`` so a paged export can enrich every
        page's effective slicer list, not just the active one.
        """
        import polars as pl

        out: list = []
        dataset = self.bridge.polars_dataset(create_if_missing=False)
        df_fallback = self.bridge.df
        data_model = getattr(self.bridge, "data_model", None)

        def _find_model_frame_for_col(col_name: str):
            if data_model is None or not getattr(data_model, "tables", None) or not col_name:
                return None, col_name
            # Support qualified 'Table.Col' as well as bare 'Col' across all model tables
            if "." in col_name:
                t_cand, c_cand = col_name.split(".", 1)
                if t_cand in data_model.tables:
                    fr = data_model.get_frame(t_cand)
                    if fr is not None and c_cand in getattr(fr, "columns", ()):
                        return fr, c_cand
            for tname in data_model.tables:
                fr = data_model.get_frame(tname)
                if fr is not None and col_name in getattr(fr, "columns", ()):
                    return fr, col_name
            return None, col_name

        def _set_dt_bounds(target_spec: dict, lo_val, hi_val) -> None:
            lo_ms = _to_epoch_ms(lo_val)
            hi_ms = _to_epoch_ms(hi_val)
            target_spec.update({
                "min": str(lo_val)[:10], "max": str(hi_val)[:10],
                "bounds_kind": "datetime",
                "min_ms": lo_ms, "max_ms": hi_ms,
                "step": 86400000,
            })

        bounds_cache = getattr(self, "_slicer_bounds_cache", None)
        if bounds_cache is None:
            bounds_cache = {}
            self._slicer_bounds_cache = bounds_cache
        ds_rev = getattr(dataset, "revision", None) if dataset is not None else None

        for source in slicers or []:
            item = dict(source or {})
            spec = dict(item.get("spec") or {})
            widget = str(item.get("widget") or "").lower()
            if widget in ("slider", "date_range") and (dataset is not None or not _df_is_empty(df_fallback)):
                try:
                    col = item.get("column")
                    if dataset is not None and col in dataset.schema:
                        cache_key = (ds_rev, col)
                        cached_spec = bounds_cache.get(cache_key) if ds_rev is not None else None
                        if cached_spec is not None:
                            spec.update(cached_spec)
                        else:
                            resolved_update: dict = {}
                            dtype = dataset.schema.get(col)
                            if dtype is not None and (dtype.is_temporal() if hasattr(dtype, "is_temporal") else dtype in (pl.Date, pl.Datetime)):
                                _b_lf = dataset.frame.select(
                                    pl.col(col).min().alias("__ly_lo"),
                                    pl.col(col).max().alias("__ly_hi"),
                                )
                                try:
                                    low, high = _b_lf.collect(engine="streaming").row(0)
                                except Exception:
                                    low, high = _b_lf.collect().row(0)
                                _set_dt_bounds(resolved_update, low, high)
                            elif dtype is not None and dtype.is_numeric():
                                _b_lf = dataset.frame.select(
                                    pl.col(col).min().alias("__ly_lo"),
                                    pl.col(col).max().alias("__ly_hi"),
                                )
                                try:
                                    low, high = _b_lf.collect(engine="streaming").row(0)
                                except Exception:
                                    low, high = _b_lf.collect().row(0)
                                resolved_update.update({"min": low, "max": high,
                                                        "step": 1 if dtype.is_integer() else 0.01,
                                                        "bounds_kind": "numeric"})
                            elif dtype in (pl.Utf8, pl.String):
                                from services.filter_service import numeric_bounds
                                b = numeric_bounds(dataset, col)
                                if b.get("kind") == "datetime":
                                    _set_dt_bounds(resolved_update, b.get("min"), b.get("max"))
                            if resolved_update:
                                spec.update(resolved_update)
                                if ds_rev is not None:
                                    if len(bounds_cache) >= 64:
                                        bounds_cache.clear()
                                    bounds_cache[cache_key] = dict(resolved_update)
                    elif not _df_is_empty(df_fallback) and col in list(df_fallback.columns):
                        from services.filter_service import numeric_bounds
                        b = numeric_bounds(df_fallback, col)
                        if b.get("kind") == "datetime":
                            _set_dt_bounds(spec, b.get("min"), b.get("max"))
                        elif b.get("kind") == "numeric":
                            spec.update({"min": b.get("min"), "max": b.get("max"),
                                         "step": 1, "bounds_kind": "numeric"})
                    else:
                        m_fr, m_col = _find_model_frame_for_col(str(col or ""))
                        if m_fr is not None:
                            m_schema = getattr(m_fr, "schema", {}) or {}
                            dtype = m_schema.get(m_col)
                            if dtype is not None and (dtype.is_temporal() if hasattr(dtype, "is_temporal") else dtype in (pl.Date, pl.Datetime)):
                                low, high = m_fr.select(
                                    pl.col(m_col).min().alias("__ly_lo"),
                                    pl.col(m_col).max().alias("__ly_hi"),
                                ).row(0)
                                _set_dt_bounds(spec, low, high)
                            elif dtype is not None and dtype.is_numeric():
                                low, high = m_fr.select(
                                    pl.col(m_col).min().alias("__ly_lo"),
                                    pl.col(m_col).max().alias("__ly_hi"),
                                ).row(0)
                                spec.update({"min": low, "max": high,
                                             "step": 1 if dtype.is_integer() else 0.01,
                                             "bounds_kind": "numeric"})
                            else:
                                from services.filter_service import numeric_bounds
                                b = numeric_bounds(m_fr, m_col)
                                if b.get("kind") == "datetime":
                                    _set_dt_bounds(spec, b.get("min"), b.get("max"))
                                elif b.get("kind") == "numeric":
                                    spec.update({"min": b.get("min"), "max": b.get("max"),
                                                 "step": 1, "bounds_kind": "numeric"})
                except Exception:
                    # NOT debug: a silent failure here leaves the slider with no
                    # bounds at all, which is exactly the bug that made a
                    # "slider" render as two date pickers and let a full-span
                    # slider report itself as filtering. A warning is the
                    # minimum -- it must be visible in any bug report.
                    log.warning("slicer bounds could not be resolved for %r; "
                                "the control will have no range",
                                item.get("column"), exc_info=True)
            item["spec"] = spec
            out.append(item)
        return out

    # -- Multi-page operations --------------------------------------------------

    def _effective_page_themes(self) -> dict[str, dict]:
        """Return per-page theme map with the active page reflecting live bridge values."""
        from services import page_state

        raw = self.bridge.get("page_themes") or {}
        out: dict[str, dict] = {
            str(pid): copy.deepcopy(blob)
            for pid, blob in (raw.items() if isinstance(raw, dict) else ())
            if isinstance(blob, dict)
        }
        active_pid = str(self.bridge.get("active_page") or page_state.DEFAULT_PAGE_ID)
        live_theme = page_state.extract_theme_from_bridge(self.bridge.get)
        if live_theme:
            out[active_pid] = live_theme
        return out

    def _refresh_page_tabs(self) -> None:
        """Refresh page tabs."""
        strip = getattr(self, "page_tabs", None)
        if strip is None:
            return
        state = self._page_state()
        strip.set_page_themes(self._effective_page_themes())
        strip.set_pages(state["pages"], state["active"])

    def _switch_page(self, pid: str) -> None:
        """Persist the outgoing page from live keys, then load *pid*."""
        from services import page_state

        state = self._page_state()
        ids = {p["id"] for p in state["pages"]}
        pid = str(pid)
        if pid not in ids:
            self._refresh_page_tabs()
            return
        if pid == state["active"]:
            self._refresh_page_tabs()
            return
        outgoing = page_state.assemble_from_bridge(self.bridge.get)
        outgoing["active"] = pid
        self._switching_page = True
        try:
            page_state.apply_to_bridge(self.bridge.set, outgoing)
        except Exception as exc:
            log.exception("page switch failed: %s", exc)
            self._refresh_page_tabs()
            return
        finally:
            self._switching_page = False
            try:
                self._slicer_state_signature = self._slicer_signature(
                    self.bridge.get("slicers", []) or [])
            except Exception:
                pass
        try:
            self._sync_style_widgets_from_bridge()
        except Exception:
            log.debug("style widget sync after page switch failed", exc_info=True)
        try:
            self._sync_tab_accent()
        except Exception:
            log.debug("tab accent sync after page switch failed", exc_info=True)
        try:
            self._sync_tab_bar_placement()
        except Exception:
            log.debug("tab placement sync after page switch failed", exc_info=True)
        self._refresh_page_tabs()
        self._sync_page_title_toggle()
        charts = []
        try:
            charts = self._active_page_charts()
            kpis = self.bridge.get("kpis", []) or []
            cols = int(self.bridge.get("grid_cols_n", 2) or 2)
            self._current_geometry(charts, kpis, cols)
        except Exception:
            log.debug("slicer geometry reload after page switch failed",
                      exc_info=True)
        self.lbl_empty.setVisible(len(charts) == 0)
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._refresh_kpis()
        self._refresh_slicer_count()
        self._refresh_story_ui()
        self._schedule_regen()

    def _page_action_add(self) -> None:
        """Create a brand-new blank page inheriting only the previous page's theme."""
        from services import page_state

        state = self._page_state()
        pages = list(state["pages"])
        pid = page_state.new_page_id()
        # A brand-new '+' page starts blank (0 KPIs, 0 slicers, 0 charts,
        # opting out of legacy global slicers) and inherits the active page's
        # theme so the user can customize it independently afterwards.
        pages.append({"id": pid, "name": f"Page {len(pages) + 1}",
                      "exclude_globals": True})
        page_themes = {
            str(k): copy.deepcopy(v)
            for k, v in (state.get("page_themes") or {}).items()
            if isinstance(v, dict)
        }
        prev_theme = page_state.extract_theme_from_bridge(self.bridge.get)
        if prev_theme:
            page_themes[state["active"]] = copy.deepcopy(prev_theme)
            page_themes[pid] = copy.deepcopy(prev_theme)
        else:
            page_themes[pid] = copy.deepcopy(page_themes.get(state["active"], {}))
        self.bridge.set("page_themes", page_themes)
        page_slicers = {
            str(k): [copy.deepcopy(s) for s in v]
            for k, v in (state.get("page_slicers") or {}).items()
            if isinstance(v, list)
        }
        page_slicers[pid] = []
        self.bridge.set("page_slicers", page_slicers)
        page_kpis = {
            str(k): [copy.deepcopy(i) for i in v]
            for k, v in (state.get("page_kpis") or {}).items()
            if isinstance(v, list)
        }
        page_kpis[pid] = []
        self.bridge.set("page_kpis", page_kpis)
        page_cards = {
            str(k): [copy.deepcopy(c) for c in v]
            for k, v in (state.get("page_cards") or {}).items()
            if isinstance(v, list)
        }
        page_cards[pid] = []
        self.bridge.set("page_cards", page_cards)
        page_geometry = {
            str(k): copy.deepcopy(g)
            for k, g in (state.get("page_geometry") or {}).items()
            if isinstance(g, dict)
        }
        page_geometry[pid] = {}
        self.bridge.set("page_geometry", page_geometry)
        self.bridge.set("pages", pages)
        self._switch_page(pid)

    def _page_action_rename(self, pid: str) -> None:
        """Perform page action rename (accepts blank space for image-only tabs)."""
        state = self._page_state()
        pid = str(pid)
        current = next((p.get("name", "") for p in state["pages"]
                        if p["id"] == pid), "")
        raw_name, ok = QInputDialog.getText(
            self, "Rename Page",
            "Page name (enter a space for a blank / image-only button):",
            text=str(current))
        if not ok or raw_name == "":
            return
        new_name = raw_name if raw_name.strip() == "" else raw_name.strip()
        pages = []
        for pg in state["pages"]:
            entry = dict(pg)
            if entry["id"] == pid:
                entry["name"] = new_name
            pages.append(entry)
        self.bridge.set("pages", pages)
        self._refresh_page_tabs()

    def _page_action_duplicate(self, pid: str) -> None:
        """Copy page *pid* -- layout included -- as a new page.

        A duplicate keeps the ARRANGEMENT (tile rectangles, the title card, KPI
        and slicer order, the page's mode) but re-keys every chart to a fresh
        uid. Sharing uids would be wrong in a way that only shows up later:
        ``chart_pages`` maps one uid to ONE page, so the copy would either steal
        the original's charts or lose them, and the copy's style/notes/meta
        lookups would collide with the original's. So each chart is cloned:
        same model and meta, new uid, and both note styles and geometry copied
        across the uid change.

        Slicers are copied as plain definitions (they carry no uid); page
        geometry for KPI/slicer cards is index-keyed, so it can be copied
        verbatim -- unlike delete, where index-keyed tiles would collide.
        """
        from services import page_state

        state = self._page_state()
        pid = str(pid)
        source = next((p for p in state["pages"] if p["id"] == pid), None)
        if source is None:
            return
        pages = list(state["pages"])
        new_pid = page_state.new_page_id()
        # The copy goes immediately AFTER its source, not at the end: that is
        # where a copied page is expected, and it keeps the tabs readable.
        insert_at = next((i for i, p in enumerate(pages) if p["id"] == pid),
                         len(pages) - 1) + 1
        base_name = str(source.get("name") or "Page")
        dup_entry = {"id": new_pid, "name": f"{base_name} copy" if base_name.strip() else base_name}
        if source.get("show_title") is False:
            dup_entry["show_title"] = False
        if source.get("exclude_globals") is True:
            dup_entry["exclude_globals"] = True
        pages.insert(insert_at, dup_entry)

        chart_pages = dict(state["chart_pages"])
        first_pid = pages[0]["id"] if pages else pid
        page_kpis = {k: [copy.deepcopy(k2) for k2 in v]
                     for k, v in state["page_kpis"].items()}
        page_slicers = {k: [copy.deepcopy(s2) for s2 in v]
                        for k, v in state["page_slicers"].items()}
        page_cards = {k: [copy.deepcopy(c2) for c2 in v]
                      for k, v in state.get("page_cards", {}).items()}
        page_geometry = {k: copy.deepcopy(v)
                         for k, v in state["page_geometry"].items()}
        page_themes = {k: copy.deepcopy(v)
                       for k, v in (state.get("page_themes") or {}).items()
                       if isinstance(v, dict)}
        if pid == state["active"]:
            live_src_theme = page_state.extract_theme_from_bridge(self.bridge.get)
            if live_src_theme:
                page_themes[pid] = copy.deepcopy(live_src_theme)
        page_themes[new_pid] = copy.deepcopy(page_themes.get(pid, {}))

        charts = list(self.bridge.get("charts", []) or [])
        owned = [str(c[0]) for c in charts
                 if c and c[0] and chart_pages.get(str(c[0]), first_pid) == pid]
        for uid in owned:
            chart_pages.setdefault(uid, pid)

        note_styles = dict(self.bridge.get("ex_chart_note_styles", {}) or {})
        image_overrides = dict(
            self.bridge.get("ex_chart_image_overrides", {}) or {})
        source_blob = dict(page_geometry.get(pid) or {})
        new_blob = copy.deepcopy(source_blob)
        renamed: dict[str, str] = {}
        new_charts = list(charts)
        by_uid = {str(c[0]): c for c in charts if c and c[0]}
        for uid in owned:
            clone_uid = f"{uid}-copy-{uuid.uuid4().hex[:6]}"
            renamed[str(uid)] = clone_uid
            chart_pages[clone_uid] = new_pid
            chart = by_uid.get(str(uid))
            if chart is not None:
                cloned_model = copy.deepcopy(chart[2]) if len(chart) > 2 else {}
                if isinstance(cloned_model, dict):
                    cloned_model["uid"] = clone_uid
                cloned_rest = [copy.deepcopy(x) for x in chart[3:]]
                new_charts.append((clone_uid, chart[1], cloned_model, *cloned_rest))
            ctype = self.bridge.get(f"chart_type_{uid}")
            if ctype is not None:
                self.bridge.set(f"chart_type_{clone_uid}", ctype)
            meta = copy.deepcopy(self.bridge.get_chart_meta(str(uid)))
            if meta:
                self.bridge.set_chart_meta(clone_uid, **meta)
            note = self.bridge.get_note(str(uid))
            if note:
                self.bridge.set_note(clone_uid, note)
            if str(uid) in note_styles:
                note_styles[clone_uid] = copy.deepcopy(note_styles[str(uid)])
            if str(uid) in image_overrides:
                image_overrides[clone_uid] = copy.deepcopy(image_overrides[str(uid)])
            if str(uid) in source_blob:
                new_blob[clone_uid] = copy.deepcopy(source_blob[str(uid)])

        # Index-keyed tiles (KPI/slicer), the title card and the page mode can be
        # copied verbatim; the SOURCE chart uids cannot -- those rectangles
        # belong to the original page's cards and the clones have their own
        # entries, so leaving them would drag the original's tiles into the copy.
        for uid in owned:
            new_blob.pop(str(uid), None)

        page_kpis[new_pid] = [copy.deepcopy(k) for k in page_kpis.get(pid, [])]
        # Slicer dicts carry their OWN page tag and optional uid. Re-tag the
        # cloned slicers to the copy page and mint fresh uids so multi-page
        # HTML/JS controls never collide across pages.
        page_slicers[new_pid] = []
        for slicer in page_slicers.get(pid, []):
            clone = copy.deepcopy(slicer)
            if page_state.slicer_page_id(clone) is not None:
                clone["page"] = new_pid
            if "uid" in clone and clone["uid"]:
                clone["uid"] = f"slicer-{uuid.uuid4().hex[:8]}"
            page_slicers[new_pid].append(clone)
        page_cards[new_pid] = []
        for scard in page_cards.get(pid, []):
            old_cid = str(scard.get("uid") or "")
            new_cid = f"card_{uuid.uuid4().hex[:8]}"
            c_clone = copy.deepcopy(scard)
            c_clone["uid"] = new_cid
            page_cards[new_pid].append(c_clone)
            if old_cid and old_cid in source_blob:
                new_blob.pop(old_cid, None)
                new_blob[new_cid] = copy.deepcopy(source_blob[old_cid])
        page_geometry[new_pid] = new_blob

        raw = {"version": 1, "active": state["active"], "pages": pages,
               "chart_pages": chart_pages,
               "page_geometry": page_geometry,
               "page_kpis": page_kpis,
               "page_slicers": page_slicers,
               "page_cards": page_cards,
               "page_themes": page_themes}
        self._switching_page = True
        try:
            if renamed:
                self.bridge.set("charts", new_charts)
                self.bridge.set("ex_chart_note_styles", note_styles)
                if image_overrides:
                    self.bridge.set("ex_chart_image_overrides", image_overrides)
            page_state.apply_to_bridge(self.bridge.set, raw)
        except Exception as exc:
            log.exception("page duplicate failed: %s", exc)
            self._refresh_page_tabs()
            return
        finally:
            self._switching_page = False
            try:
                self._slicer_state_signature = self._slicer_signature(
                    self.bridge.get("slicers", []) or [])
            except Exception:
                pass
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._refresh_page_tabs()
        self._switch_page(new_pid)
        log.info("duplicated page %s -> %s (%d charts re-keyed)",
                 pid, new_pid, len(renamed))

    def _page_action_delete(self, pid: str) -> None:
        """Perform page action delete."""
        from services import page_state

        state = self._page_state()
        pages = list(state["pages"])
        if len(pages) <= 1:
            QMessageBox.information(self, "Delete Page",
                                    "A report needs at least one page.")
            return
        pid = str(pid)
        victim = next((p for p in pages if p["id"] == pid), None)
        if victim is None:
            return
        reply = QMessageBox.question(
            self, "Delete Page",
            f"Delete page '{victim.get('name', pid)}'?\n\n"
            "Its charts, KPIs and slicers move to the first remaining page.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        remaining = [p for p in pages if p["id"] != pid]
        target = remaining[0]["id"]
        chart_pages = dict(state["chart_pages"])
        for uid, owner in list(chart_pages.items()):
            if owner == pid:
                chart_pages[uid] = target
        page_kpis = {k: list(v) for k, v in state["page_kpis"].items()}
        page_slicers = {k: [dict(s) for s in v] for k, v in state["page_slicers"].items()}
        page_geometry = {k: dict(v) for k, v in state["page_geometry"].items()}
        page_kpis[target] = page_kpis.get(target, []) + page_kpis.pop(pid, [])
        page_slicers[target] = page_slicers.get(target, []) + page_slicers.pop(pid, [])
        victim_blob = dict(page_geometry.pop(pid, {}) or {})
        # Chart tiles (and only those) survive the move by uid; KPI/slicer
        # tiles would collide on bare indices, so those cards auto-place.
        merged_blob = dict(page_geometry.get(target) or {})
        for key, value in victim_blob.items():
            ks = str(key)
            if ks == _MODE_KEY or ks.isdigit() or ks.startswith("slicer:") or ks == _TITLE_UID:
                continue
            merged_blob[ks] = value
        page_geometry[target] = merged_blob
        active = target if state["active"] == pid else state["active"]
        raw = {"version": 1, "active": active, "pages": remaining,
               "chart_pages": chart_pages,
               "page_geometry": page_geometry,
               "page_kpis": page_kpis,
               "page_slicers": page_slicers}
        self._switching_page = True
        try:
            page_state.apply_to_bridge(self.bridge.set, raw)
        except Exception as exc:
            log.exception("page delete failed: %s", exc)
            self._refresh_page_tabs()
            return
        finally:
            self._switching_page = False
            try:
                self._slicer_state_signature = self._slicer_signature(
                    self.bridge.get("slicers", []) or [])
            except Exception:
                pass
        self._refresh_page_tabs()
        try:
            charts = self._active_page_charts()
            kpis = self.bridge.get("kpis", []) or []
            cols = int(self.bridge.get("grid_cols_n", 2) or 2)
            self._current_geometry(charts, kpis, cols)
        except Exception:
            log.debug("slicer geometry reload after page switch failed",
                      exc_info=True)
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._refresh_kpis()
        self._refresh_slicer_count()
        self._refresh_story_ui()
        self._schedule_regen()

    def _on_timestamp_toggled(self, checked: bool) -> None:
        """Show/hide the report-timestamp CARD with an in-place splice.

        Deliberately does NOT touch `ex_meta` (the row-count chip): a user
        ticking "Show report timestamp" is asking for a date, not a row count,
        and the two used to be the same switch.

        E: this used to call _schedule_regen(), i.e. rebuild the WHOLE document
        for one independent card. Two consequences the user reported at once:
        the toggle took as long as a full export, and because a rebuild replaces
        every tile, ticking the box "reset all canvas elements". Splicing one
        card in or out leaves every other card exactly as it was.
        """
        self.bridge.set("ex_timestamp", bool(checked))
        if self._splice_timestamp_card():
            # The card changed, so the export must too -- but the CANVAS does
            # not need rebuilding for it.
            self._sync_timestamp_export_state()
            return
        # No loaded canvas (or the splice failed): fall back to a full rebuild,
        # which is correct, just slower.
        self._schedule_regen()

    def _sync_timestamp_export_state(self) -> None:
        """Keep the export inputs in step after an in-place timestamp toggle.

        The saved file still needs the card, and the payload/spec snapshot is
        rebuilt on export anyway -- this only refreshes the cached snapshot so
        an export started immediately after the toggle sees the new state.
        """
        try:
            snap = getattr(self, "_pending_snap", None)
            if isinstance(snap, dict):
                snap["timestamp"] = self._timestamp_tile()
            self._last_inputs_payload = getattr(self, "_last_inputs_payload", {})
        except Exception:
            log.debug("timestamp export state not refreshed", exc_info=True)

    def _splice_timestamp_card(self) -> bool:
        """Insert or remove the timestamp card in the loaded canvas.

        Returns False when there is no ready canvas or the splice raised, so the
        caller can fall back to a full regeneration.
        """
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready():
            return False
        try:
            from modules.echarts_export import _page_tiles, _timestamp_board
            from modules.report_editor import timestamp_toggle_js

            tile = self._timestamp_tile()
            html = ""
            if tile is not None:
                board = _timestamp_board(tile)
                tiles, _charts, _h, _n = _page_tiles(
                    board, width=1600.0,
                    text_color=lambda v, fb: v or fb)
                html = "".join(tiles)
            canvas.run_js(timestamp_toggle_js(html))
            return True
        except Exception:
            log.exception("timestamp card splice failed; rebuilding instead")
            return False

    def _timestamp_tile(self) -> Optional[dict]:
        """The report timestamp as a real card, or None when switched off.

        "Show timestamp" enabled a fixed-position badge that displayed a ROW
        COUNT. That is a different fact, and a corner chip cannot be dragged,
        auto-placed or tidied. This emits an actual tile object so the
        timestamp behaves like the other cards; the interactive row counter
        stays separate and separately labelled.
        """
        if not bool(self.bridge.get("ex_timestamp", False)):
            return None
        import datetime as _dt
        stamp = _dt.datetime.now().strftime("%d %b %Y, %H:%M")
        # Board geometry contract: x/w are pixels across a 1600px board, y/h are
        # pixels. Default puts it top-right, clear of the title band, and it can
        # then be dragged anywhere and the position sticks per page.
        geometry = {"x": 1120, "y": 10, "w": 460, "h": 34}
        try:
            state = self._page_state()
            stored = ((state.get("page_geometry") or {}).get(state["active"])
                      or {}).get(_TIMESTAMP_UID)
            if isinstance(stored, dict) and stored:
                geometry.update({k: stored[k] for k in ("x", "y", "w", "h")
                                 if k in stored})
        except Exception:
            pass
        return {
            "id": _TIMESTAMP_UID,
            "kind": "timestamp",
            "title": "Report timestamp",
            "geometry": geometry,
            "properties": {"text": f"Generated {stamp}", "role": "timestamp"},
        }

    def _pages_payload(self, raw_charts: list, state: dict) -> Optional[list]:
        """Build the per-page payload for the paged export, or None.

        Returns None when the report has a single page -- the saved file is
        then byte-identical to a pre-pages export.

        Figures are NOT re-baked per page: the embedded live engine filters
        every chart from its own page's selection on load, which is the same
        live architecture the single-page export uses. Slicer values are
        memoised by the filter service, so a second export is cheap.
        """
        from services.export_service import build_export_charts

        pages = state.get("pages") or []
        if len(pages) < 2:
            return None
        raw_charts = list(raw_charts or [])
        first_pid = pages[0]["id"]
        chart_pages = state.get("chart_pages") or {}
        meta_map = {c[0]: self.bridge.get_chart_meta(c[0]) for c in raw_charts}
        notes = {c[0]: self.bridge.get_note(c[0]) for c in raw_charts}
        globs = [dict(s) for s in (state.get("page_slicers") or {}).get("__global__", [])
                 if isinstance(s, dict)]
        page_themes_map = state.get("page_themes") or {}
        out: list = []
        for page in pages:
            pid = page["id"]
            local = [c for c in raw_charts
                     if chart_pages.get(str(c[0]), first_pid) == pid]
            kpis = [dict(k) for k in (state.get("page_kpis") or {}).get(pid, [])
                    if isinstance(k, dict)]
            cards = [dict(c) for c in (state.get("page_cards") or {}).get(pid, [])
                     if isinstance(c, dict)]
            effective = [] if page.get("exclude_globals") is True else [dict(s) for s in globs]
            effective += [dict(s) for s in (state.get("page_slicers") or {}).get(pid, [])
                          if isinstance(s, dict)]
            effective = self._enriched_slicer_defs(effective)
            ptheme = dict(page_themes_map.get(pid) or {}) if isinstance(page_themes_map.get(pid), dict) else {}
            p_chart_themes = ptheme.get("ex_chart_themes") if isinstance(ptheme.get("ex_chart_themes"), dict) else (self.bridge.get("ex_chart_themes", {}) or {})
            export_charts = build_export_charts(
                local, meta_map=meta_map, notes=notes,
                chart_themes=p_chart_themes,
            )
            values = self._slicer_values(effective, self.bridge.df, data_model=getattr(self.bridge, 'data_model', None))
            tile_g, kpi_g, slicer_g = self._split_geometry_blob(
                (state.get("page_geometry") or {}).get(pid) or {})
            stamp = self._timestamp_tile()
            raw_pname = page.get("name")
            pname = str(raw_pname) if (raw_pname is not None and str(raw_pname) != "") else pid
            out.append({"id": pid, "name": pname,
                        "show_title": bool(page.get("show_title", True)),
                        "theme": ptheme,
                        "charts": export_charts,
                        "timestamp": stamp,
                        "kpis": kpis,
                        "cards": cards,
                        "slicers": effective,
                        "slicer_values": values,
                        "tile_geometry": tile_g,
                        "kpi_geometry": kpi_g,
                        "slicer_geometry": slicer_g})
        return out

    def _dataset_row_count(self) -> int:
        """Cheaply inspect dataset row count (cached per dataset object/revision)."""
        df = self.bridge.df
        if df is not None and not _df_is_empty(df):
            if hasattr(df, "height"):
                return int(df.height)
            return int(len(df))
        dataset = self.bridge.polars_dataset(create_if_missing=False)
        if dataset is None:
            return 0
        rev = getattr(dataset, "revision", None)
        cache = getattr(self, "_row_count_cache", None)
        if cache is not None and cache[0] == rev:
            return int(cache[1])
        cached_n = getattr(dataset, "_row_count", None)
        if cached_n is None:
            cached_n = getattr(dataset, "n_rows", None)
        if isinstance(cached_n, int) and cached_n >= 0:
            n = cached_n
        else:
            try:
                import polars as pl
                n = int(dataset.frame.select(pl.len()).collect(engine="streaming").item())
            except Exception:
                try:
                    import polars as pl
                    n = int(dataset.frame.select(pl.len()).collect().item())
                except Exception:
                    n = 0
        try:
            if getattr(dataset, "_row_count", None) is None:
                setattr(dataset, "_row_count", n)
        except Exception:
            pass
        self._row_count_cache = (rev, n)
        return n

    def cancel_workers(self) -> None:
        """Retire all active background QThreads owned by DashboardPage before teardown."""
        from desktop.workers import retire_worker
        for attr in (
            "_inputs_worker",
            "_preview_worker",
            "_pushdown_worker",
            "_export_inputs_worker",
            "_export_worker",
            "_autoload_worker",
            "_dash_cloud_worker",
            "_dash_cloud_read_worker",
            "_dash_compose_worker",
        ):
            w = getattr(self, attr, None)
            if w is not None:
                setattr(self, attr, None)
                try:
                    retire_worker(w)
                except Exception:
                    pass
        for list_attr in ("_payload_col_workers", "_retiring_cloud_workers"):
            ws = list(getattr(self, list_attr, None) or [])
            if hasattr(self, list_attr):
                setattr(self, list_attr, [])
            for w in ws:
                try:
                    retire_worker(w)
                except Exception:
                    pass

    def _snapshot_inputs(self) -> dict:
        """Cheap bridge reads for the background input assembler.

        Everything here is a reference copy or a small dict -- no recipe
        re-runs, no downsampling, no JSON. The heavy work happens in
        ReportInputsWorker; this must stay instant because it runs on the
        UI thread after every drag release and slicer click.
        """
        all_charts = self.bridge.get("charts", [])
        raw_charts = list(all_charts)
        page_state = self._page_state()
        active_pid = page_state["active"]
        first_pid = page_state["pages"][0]["id"]
        chart_pages = dict(page_state["chart_pages"])
        # Every chart belongs to exactly one page; charts that have never been
        # seen (generated while some page was active) land on the active page.
        dirty = False
        for c in all_charts or []:
            uid = str(c[0]) if c else ""
            if uid and uid not in chart_pages:
                chart_pages[uid] = active_pid
                dirty = True
        if dirty:
            self.bridge.set("chart_pages", chart_pages)
        charts = [c for c in all_charts or []
                  if chart_pages.get(str(c[0]), first_pid) == active_pid]
        # ENRICHED, exactly like the exporter (line ~4274). The canvas draws
        # its own slicer DOM in JavaScript and needs real bounds + bounds_kind
        # to know a datetime slider is temporal; handing it raw definitions is
        # why the live preview disagreed with the exported document. Bounds
        # come from the cached dataset schema, so this stays cheap.
        slicers = self._enriched_slicer_defs(
            list(self.bridge.get("slicers", []) or []))
        cols = int(self.bridge.get("grid_cols_n", 2))
        tile_geom, kpi_geom = self._current_geometry(charts,
            self.bridge.get("kpis", []), cols)
        # Materialize the first auto-placement/migration once, before a user
        # can drag. Later geometry events can then patch exactly one object
        # instead of re-running layout discovery for the whole canvas.
        normalized_geometry = {
            **tile_geom, **kpi_geom,
            **{f"slicer:{key}": value for key, value in
               (getattr(self, "_slicer_geom", {}) or {}).items()},
            _MODE_KEY: _FREE_MODE,
        }
        if dict(self.bridge.get("tile_geometry", {}) or {}) != normalized_geometry:
            self._persist_geometry(tile_geom, kpi_geom, cols, regen=False)
        all_recipes = {c[0]: r for c in (all_charts or [])
                       for r in (self._chart_recipe(c[0]),) if r}
        row_count = self._dataset_row_count()
        pushdown_mode = bool(row_count > 50_000)
        all_kpis = list(self.bridge.get("kpis", []) or [])
        all_slicers = list(slicers)
        if len(page_state.get("pages") or []) >= 2:
            for pid_k, pid_kpis in (page_state.get("page_kpis") or {}).items():
                if pid_k != active_pid and isinstance(pid_kpis, list):
                    all_kpis.extend(k for k in pid_kpis if isinstance(k, dict))
            for pid_s, pid_slicers in (page_state.get("page_slicers") or {}).items():
                if pid_s != active_pid and pid_s != "__global__" and isinstance(pid_slicers, list):
                    all_slicers.extend(s for s in pid_slicers if isinstance(s, dict))
        return {
            "token": self._regen_token + 1,
            "charts": charts,
            "kpis": self.bridge.get("kpis", []),
            "story_cards": list(self.bridge.get("story_cards", []) or []),
            "slicers": slicers,
            "df": self.bridge.df,
            # Use the already-imported Polars snapshot for live report data
            # when available; creating a compatibility copy here would put a
            # full-frame conversion back on the UI thread.
            "polars_dataset": self.bridge.polars_dataset(create_if_missing=False),
            "data_model": getattr(self.bridge, "data_model", None),
            "recipes": {c[0]: r for c in charts
                          for r in (self._chart_recipe(c[0]),) if r},
            "payload_recipes": all_recipes,
            "payload_slicers": all_slicers,
            "payload_kpis": all_kpis,
            "meta_map": {uid: self.bridge.get_chart_meta(uid)
                           for uid, _, _ in charts},
            "notes": {uid: self.bridge.get_note(uid)
                        for uid, _, _ in charts},
            "chart_themes": dict(self.bridge.get("ex_chart_themes", {}) or {}),
            "session_name": (self.session_name.text().strip()
                               or "Lytrize Report"),
            "orientation": ("landscape"
                              if self.layout_mode.currentText() == "Landscape"
                              else "portrait"),
            "state": self._export_style_dict(),
            "dashboard_title": self.dash_title.text(),
            "show_title": self._active_page_show_title(),
            "grid_cols_n": cols,
            "tile_geometry": tile_geom,
            "kpi_geometry": kpi_geom,
            "slicer_geometry": dict(
                getattr(self, "_slicer_geom", {}) or {}),
            "geometry_mode": "free",
            "active_page": active_pid,
            "page_list": page_state["pages"],
            "chart_pages": chart_pages,
            "raw_charts": raw_charts,
            "row_count": row_count,
            "pushdown_mode": bool(pushdown_mode or getattr(self.bridge, "data_model", None) is not None),
            # The report timestamp travels as its own card (see
            # _timestamp_tile); None when the switch is off, which is what
            # keeps a timestamp-free export byte-identical.
            "timestamp": self._timestamp_tile(),
            # Live canvas previews are always single-page and ReportPreviewWorker
            # rejects pages!=None; building per-page payloads synchronously here
            # stalled the UI thread whenever len(pages) >= 2. Multi-page export
            # builds pages lazily in _on_export_inputs_ready (and in tests via
            # direct _pages_payload calls).
            "pages": None,
        }

    def _regen_preview(self) -> None:
        """Assemble inputs off-thread, then build the report, then show it."""
        if not getattr(self, "report_canvas", None) or \
                not self.report_canvas.is_available():
            return
        # Two-stage pipeline. Stage 1 (ReportInputsWorker) re-runs
        # slicer-affected recipes + builds the payload OFF the UI thread --
        # that synchronous work after every drag release was the "whole app
        # freezes" report. Stage 2 (ReportPreviewWorker) renders the HTML as
        # before. Both stages carry the SAME token so a newer request
        # discards a stale one at either step.
        #
        # The SAME inputs the saved file is built from, rather than a second
        # reconstruction of them. The worker is handed the already-built
        # export tuples because that is the only copy carrying notes and
        # chart_type: the raw session charts are bare (uid, title, fig), so
        # rebuilding them inside the worker silently dropped both -- the canvas
        # then showed charts with no notes while the exported file had them,
        # which is precisely the preview/actual disagreement this design exists
        # to eliminate.
        snap = self._snapshot_inputs()
        self._regen_token = snap["token"]
        token = snap["token"]
        self._pending_snap = snap
        from desktop.workers import ReportInputsWorker
        # Single-flight: cancel any in-flight stage so at most one inputs
        # build runs at a time. Without this a burst of drags/slider ticks
        # each spawn a thread, and several full recipe re-runs over millions
        # of rows contend for the GIL/CPU at once -- the "choppy / freezes"
        # report. The new worker supersedes the old by token anyway.
        self._cancel_worker(getattr(self, "_inputs_worker", None))
        worker = ReportInputsWorker(token, snap, parent=self)
        worker.ready.connect(self._on_inputs_ready)
        worker.failed.connect(self._on_preview_failed)
        worker.finished.connect(worker.deleteLater)
        self._inputs_worker = worker
        worker.start()

    @staticmethod
    def _cancel_worker(worker) -> None:
        """Ask *worker* to stop and detach stale callbacks, if still running."""
        if worker is None:
            return
        try:
            for sig_name in ("ready", "failed"):
                sig = getattr(worker, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect()
                    except (TypeError, RuntimeError):
                        pass
            if worker.isRunning():
                worker.requestInterruption()
        except RuntimeError:
            pass

    def _on_inputs_ready(self, token: int, partial: dict) -> None:
        """Stage 1 done: merge worker results, kick off the HTML build."""
        if token != self._regen_token:
            return
        snap = getattr(self, "_pending_snap", None) or {}
        pay = dict(partial.get("report_payload") or {})
        self._last_inputs_payload = pay
        self._pushdown_mode = bool(pay.get("pushdown"))
        d = dict(snap)
        d.update(partial)
        # Supersede any in-flight stage-2 build before starting this one, so a
        # rapid burst does not run several multi-second HTML builds at once.
        self._cancel_worker(getattr(self, "_preview_worker", None))
        worker = ReportPreviewWorker(
            d["export_charts"],
            d["session_name"],
            d["state"],
            token,
            orientation=d["orientation"],
            kpis=d["kpis"],
            dashboard_title=d["dashboard_title"],
            grid_cols_n=d["grid_cols_n"],
            tile_geometry=d["tile_geometry"],
            kpi_geometry=d["kpi_geometry"],
            slicers=d["slicers"],
            slicer_geometry=d["slicer_geometry"],
            slicer_values=d["slicer_values"],
            geometry_mode=d["geometry_mode"],
            extra_css=self._preview_extra_css(),
            report_payload=d.get("report_payload"),
            report_specs=d.get("report_specs"),
            # The timestamp is a CARD and must reach the LIVE canvas, not just
            # the saved file. Without this the "Show report timestamp" switch
            # changed nothing on screen -- only the exported HTML carried it.
            timestamp=d.get("timestamp"),
            story_cards=d.get("story_cards"),
            show_title=bool(d.get("show_title", True)),
            # Keep the interactive payload out of the parsed document and hand
            # it back to be written beside it -- but ONLY when the canvas really
            # has a web view to fetch it with. Without one (QtWebEngine missing)
            # the document must stay self-contained or it has no data at all.
            canvas_sidecar=bool(getattr(self.report_canvas, "has_webview", False)),
            # 1a: NO pages= here. ReportPreviewWorker has no such parameter, so
            # passing it raised TypeError: unexpected keyword argument 'pages'
            # on EVERY _on_inputs_ready -- the live preview crashed outright.
            # It would also be wrong even if accepted: build_export_report
            # raises "paged export is a static artifact; the editor overlay is
            # single-page only" when pages and editor=True are both given. The
            # canvas is single-page by design; _switch_page swaps the bridge's
            # charts and regenerates for the newly active page.
            parent=self,
        )
        worker.ready.connect(self._on_preview_ready)
        worker.failed.connect(self._on_preview_failed)
        worker.finished.connect(worker.deleteLater)
        self._preview_worker = worker
        worker.start()

    def _sync_tab_accent(self) -> None:
        """Point the page-tab strip at the board's current accent colour.

        Falls back to the built-in indigo when the user clears the override
        (an empty Accent means "follow the built-in report palette").
        """
        try:
            default = _STYLE_DEFAULTS.get("ex_accent", _PageTabBar._DEFAULT_ACCENT)
            accent = str(self.bridge.get("ex_accent", default) or default).strip()
            if self.page_tabs is not None:
                tab_style = {k: self.bridge.get(k, _STYLE_DEFAULTS.get(k))
                             for k in _STYLE_DEFAULTS if k.startswith("ex_tab_")}
                self.page_tabs.set_accent(
                    accent, tab_style, page_themes=self._effective_page_themes())
        except Exception as exc:
            log.debug("tab accent sync skipped: %s", exc)

    @staticmethod
    def _preview_extra_css() -> str:
        """Fonts the canvas must be offered explicitly.

        Chromium cannot see fonts registered with Qt, so without this a chosen
        family silently substitutes and the canvas would promise a font the
        exported file never actually uses.
        """
        try:
            from font_bundle import font_face_css
            return font_face_css()
        except Exception:
            log.debug("bundled font CSS unavailable for canvas", exc_info=True)
            return ""

    @staticmethod
    def _render_context(snap: dict) -> tuple:
        """Cheap equality snapshot of board-level shell settings."""
        notes = {u: t for u, t in (snap.get("notes") or {}).items()
                   if str(t or "").strip()}
        return (snap.get("session_name"), snap.get("dashboard_title"),
                snap.get("orientation"), snap.get("state"),
                snap.get("kpis"), snap.get("story_cards"),
                snap.get("slicers"), notes,
                int(snap.get("grid_cols_n") or 2),
                snap.get("active_page"),
                tuple(str(p.get("id")) for p in (snap.get("page_list") or ())))

    def _board_shell_context(self) -> tuple:
        """Shell attributes that require a full HTML document reload if changed."""
        page_state = self._page_state()
        orientation = ("landscape"
                       if self.layout_mode.currentText() == "Landscape"
                       else "portrait")
        return (
            orientation,
            page_state.get("active"),
            tuple(str(p.get("id")) for p in (page_state.get("pages") or ())),
        )

    def _chart_sig(self, chart, state: Optional[dict] = None) -> tuple:
        """Fast identity/content signature for incremental chart reconciliation."""
        uid = str(chart[0]) if chart else ""
        title = str(chart[1] or "") if chart and len(chart) > 1 else ""
        model = chart[2] if chart and len(chart) > 2 else None
        note = str(self.bridge.get_note(uid) or "")
        meta = dict(self.bridge.get_chart_meta(uid) or {})
        overrides = (state or self.bridge.get("ex_chart_image_overrides") or {})
        if isinstance(overrides, dict) and "ex_chart_image_overrides" in overrides:
            overrides = overrides.get("ex_chart_image_overrides") or {}
        img_ov = dict(overrides.get(uid) or {}) if isinstance(overrides, dict) else {}
        themes = (state or {}).get("ex_chart_themes") or self.bridge.get("ex_chart_themes") or {}
        theme_name = str(themes.get(uid) or "") if isinstance(themes, dict) else ""
        return (title, model, note, meta, img_ov, theme_name)

    @staticmethod
    def _chart_sig_matches(prev: Optional[tuple], cur: tuple) -> bool:
        """Perform chart sig matches."""
        if prev is None or len(prev) != len(cur):
            return False
        return (
            prev[0] == cur[0]
            and prev[1] is cur[1]
            and prev[2] == cur[2]
            and prev[3] == cur[3]
            and prev[4] == cur[4]
            and prev[5] == cur[5]
        )

    def _commit_render(self, snap: dict, *, injected: bool) -> None:
        """Perform commit render."""
        charts = list(snap.get("charts") or [])
        state = snap.get("state") or {}
        self._rendered_uids = {c[0] for c in charts if c and c[0]}
        self._rendered_fig_sigs = {
            str(c[0]): self._chart_sig(c, state)
            for c in charts if c and c[0]
        }
        self._last_render_context = self._render_context(snap)
        self._last_board_context = (
            snap.get("orientation"),
            snap.get("active_page"),
            tuple(str(p.get("id")) for p in (snap.get("page_list") or ())),
        )
        payload = getattr(self, "_last_inputs_payload", None) or {}
        if not injected:
            self._rendered_payload_cols = frozenset(payload.get("columns") or ())
            self._rendered_has_live = bool(payload.get("columns") or payload.get("pushdown"))
            self._inflight_payload_cols = set()

    def _ensure_payload_columns_async(self, needed_columns) -> None:
        """Stream any newly referenced columns into the live worker off-thread."""
        if getattr(self, "_pushdown_mode", False):
            return
        if not getattr(self, "_rendered_has_live", False):
            return
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready():
            return
        known = set(getattr(self, "_rendered_payload_cols", ())) | set(
            getattr(self, "_inflight_payload_cols", ()))
        missing = [str(c) for c in (needed_columns or []) if c and str(c) not in known]
        if not missing:
            return
        dataset = self.bridge.polars_dataset(create_if_missing=False)
        df = self.bridge.df
        if dataset is None and _df_is_empty(df):
            return
        from desktop.workers import PayloadColumnsWorker
        self._inflight_payload_cols.update(missing)
        self._payload_col_token += 1
        worker = PayloadColumnsWorker(
            self._payload_col_token, missing,
            polars_dataset=dataset, df=df, parent=None,
        )
        self._payload_col_workers.append(worker)
        worker.ready.connect(self._on_payload_columns_ready)
        worker.failed.connect(lambda _tok, _err, cols=missing, w=worker:
                              self._on_payload_columns_failed(cols, w))
        worker.finished.connect(lambda w=worker: (
            self._payload_col_workers.remove(w)
            if w in self._payload_col_workers else None,
            w.deleteLater(),
        ))
        worker.start()

    def _on_payload_columns_ready(self, _token: int, cols: list, payload: dict) -> None:
        """Handle the payload columns ready event."""
        for c in cols or []:
            self._inflight_payload_cols.discard(str(c))
        cols_list = (payload or {}).get("columns") or []
        if not cols_list:
            return
        self._rendered_payload_cols = frozenset(
            set(self._rendered_payload_cols) | {str(c) for c in cols_list if c}
        )
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready():
            return
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False)
        canvas.run_js(
            "window.__lytrizeAppendPayloadColumns&&"
            f"window.__lytrizeAppendPayloadColumns({encoded});"
        )

    def _on_payload_columns_failed(self, cols: list, _worker=None) -> None:
        """Handle the payload columns failed event."""
        for c in cols or []:
            self._inflight_payload_cols.discard(str(c))

    def _active_page_charts(self) -> list:
        """Perform active page charts."""
        all_charts = self.bridge.get("charts", []) or []
        page_state = self._page_state()
        active_pid = page_state["active"]
        first_pid = page_state["pages"][0]["id"]
        chart_pages = dict(page_state["chart_pages"])
        dirty = False
        for c in all_charts:
            uid = str(c[0]) if c else ""
            if uid and uid not in chart_pages:
                chart_pages[uid] = active_pid
                dirty = True
        if dirty:
            self.bridge.set("chart_pages", chart_pages)
        return [c for c in all_charts
                if c and chart_pages.get(str(c[0]), first_pid) == active_pid]

    def _try_reconcile_charts_live(self) -> bool:
        """Apply chart adds, edits, and removals directly to the live DOM (<25ms).

        Avoids triggering ``ReportInputsWorker`` + ``ReportPreviewWorker`` +
        full ``QWebEngineView.set_report(html)`` reload on 500k+ row datasets.
        Streams any newly referenced columns asynchronously in the background.
        """
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready():
            return False
        if not getattr(self, "_rendered_has_live", False) and self._dataset_row_count() > 0:
            # Board was previously rendered with 0 charts/slicers (live=False, no Web Worker).
            # Force one clean rebuild so charts and slicers mount with live filtering active.
            return False
        rendered_uids = getattr(self, "_rendered_uids", None)
        if rendered_uids is None:
            return False
        if self._board_shell_context() != getattr(self, "_last_board_context", None):
            return False

        page_charts = self._active_page_charts()
        current_uids = [str(c[0]) for c in page_charts if c and c[0]]
        current_set = set(current_uids)
        by_uid = {str(c[0]): c for c in page_charts if c and c[0]}
        state = self._export_style_dict()
        prev_sigs = getattr(self, "_rendered_fig_sigs", {}) or {}

        removed_uids = [u for u in rendered_uids if u not in current_set]
        added_uids = [u for u in current_uids if u not in rendered_uids]
        edited_uids = [
            u for u in current_uids
            if u in rendered_uids
            and not self._chart_sig_matches(prev_sigs.get(u), self._chart_sig(by_uid[u], state))
        ]

        if not removed_uids and not added_uids and not edited_uids:
            # Nothing changed since the last render -- 0ms fast exit!
            return True

        cols = int(self.bridge.get("grid_cols_n", 2) or 2)
        kpis = list(self.bridge.get("kpis", []) or [])
        tile_geom, kpi_geom = self._current_geometry(page_charts, kpis, cols)
        self._persist_geometry(tile_geom, kpi_geom, cols, regen=False)
        notes = {uid: self.bridge.get_note(uid) for uid in current_uids}

        from services.export_service import apply_theme_to_chart_model
        from modules.echarts_export import chart_fragments_for_injection
        from modules.report_editor import injection_js, removal_js, update_charts_js

        chart_themes = dict(state.get("ex_chart_themes") or self.bridge.get("ex_chart_themes") or {})
        def _themed_tuples(items):
            out = []
            for ch in items:
                p = chart_themes.get(str(ch[0]))
                if p and isinstance(ch[2], dict):
                    out.append((ch[0], ch[1], apply_theme_to_chart_model(ch[2], str(p)), *ch[3:]))
                else:
                    out.append(ch)
            return out

        edited_fragments = []
        if edited_uids:
            edited_charts = _themed_tuples([by_uid[u] for u in edited_uids])
            built = chart_fragments_for_injection(
                edited_charts, tile_geom, notes=notes, state=state,
                board_width=1600.0, z_index_base=100)
            if built is None:
                return False
            edited_fragments = built

        added_fragments = []
        if added_uids:
            added_charts = _themed_tuples([by_uid[u] for u in added_uids])
            built = chart_fragments_for_injection(
                added_charts, tile_geom, notes=notes, state=state,
                board_width=1600.0, z_index_base=100 + len(current_uids))
            if built is None:
                return False
            added_fragments = built

        # Cancel any pending full-rebuild timers/workers now that we are patching live
        self._regen_fast.stop()
        self._regen_slow.stop()
        self._cancel_worker(getattr(self, "_inputs_worker", None))
        self._cancel_worker(getattr(self, "_preview_worker", None))

        if removed_uids:
            canvas.run_js(removal_js(removed_uids))
        if edited_fragments:
            canvas.run_js(update_charts_js(edited_fragments))
        if added_fragments:
            canvas.run_js(injection_js(added_fragments))

        self._rendered_uids = set(current_uids)
        self._rendered_fig_sigs = {
            u: self._chart_sig(by_uid[u], state) for u in current_uids
        }

        if added_uids or edited_uids:
            try:
                from modules.report_data import payload_columns
                changed_recipes = {
                    u: r for u in (added_uids + edited_uids)
                    for r in (self._chart_recipe(u),) if r
                }
                needed_cols = payload_columns(changed_recipes, [], [])
                self._ensure_payload_columns_async(needed_cols)
            except Exception:
                log.debug("incremental payload column check skipped", exc_info=True)
        return True

    def _try_inject_charts(self, added, snap: dict) -> bool:
        """Splice cards for added charts into the loaded canvas, no reload."""
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready():
            return False
        if not getattr(self, "_rendered_has_live", False) and self._dataset_row_count() > 0:
            return False
        shell_ctx = (
            snap.get("orientation"),
            snap.get("active_page"),
            tuple(str(p.get("id")) for p in (snap.get("page_list") or ())),
        )
        if shell_ctx != getattr(self, "_last_board_context", None):
            return False
        added_charts = [c for c in (snap.get("charts") or []) if c and c[0] in added]
        if not added_charts:
            return False
        try:
            from modules.echarts_export import chart_fragments_for_injection
            fragments = chart_fragments_for_injection(
                added_charts, snap.get("tile_geometry") or {},
                notes=snap.get("notes") or {}, state=snap.get("state") or {},
                board_width=1600.0, z_index_base=100)
        except Exception:
            log.debug("chart fragment build failed; full reload", exc_info=True)
            return False
        if not fragments:
            return False
        from modules.report_editor import injection_js
        canvas.run_js(injection_js(fragments))
        if getattr(self, "_rendered_has_live", False):
            try:
                from modules.report_data import payload_columns
                recipes = snap.get("recipes") or {}
                needed = payload_columns(
                    {c[0]: recipes.get(c[0]) or {} for c in added_charts}, [], []
                )
                self._ensure_payload_columns_async(needed)
            except Exception:
                pass
        log.info("injected %d chart card(s) into the live canvas", len(fragments))
        return True

    def _on_preview_ready(self, token: int, html: str, payload_text: str = "") -> None:
        """Show a finished build -- unless a newer one superseded it.

        ``payload_text`` is the interactive dataset when the document carries
        it as a sidecar file rather than embedded. Writing it beside the HTML
        and letting the page fetch it after the cards are painted is what cut
        first-paint on a 1.3 M-row board from 2.03 s to 0.34 s.
        """
        if token != self._regen_token:
            return
        snap = getattr(self, "_pending_snap", None) or {}
        added = getattr(self, "_pending_added_uids", None) or []
        self._pending_added_uids = []
        if added and self._try_inject_charts(set(added), snap):
            self._commit_render(snap, injected=True)
            return
        self.report_canvas.set_report(html, payload_text)
        self._commit_render(snap, injected=False)

    def _on_preview_failed(self, token: int, error: str) -> None:
        """Handle the preview failed event."""
        if token != self._regen_token:
            return
        log.error("dashboard preview build failed: %s", error)

    # __GEOM__
    # -- Geometry ---------------------------------------------------------
    # Python is the authority. The page's overlay measures the live CSS grid and
    # PROPOSES a placement; everything is clamped and de-overlapped here before
    # it is stored or exported, so a malformed proposal can never reach the
    # report as invalid CSS (a browser discards "grid-column: -4 / span 2" and
    # silently full-bleeds the card instead).

    def _gap_px(self) -> float:
        """The report's card gap in pixels -- the spacing tidy re-flows to.

        Read from the exporter's own density table rather than from a constant
        here. That table is what actually decides the report's gap, and a second
        copy of the numbers is a second thing to forget to update: tidy would
        then re-flow the board to a spacing the exported file does not use.
        """
        from services.export_service import build_export_theme
        theme = build_export_theme(self._current_style_dict())
        return float(theme.get("gap", 24))

    def _card_height(self) -> float:
        """Default height for a newly placed card, from the report's own setting."""
        return float(self.bridge.get("ex_chart_h", _STYLE_DEFAULTS["ex_chart_h"])
                     or _STYLE_DEFAULTS["ex_chart_h"])

    def _current_geometry(self, charts, kpis, cols: int = 2) -> tuple:
        """The chart and KPI tile maps for the current board.

        KPI tiles are keyed "0", "1"... so both maps live in one persisted blob
        and the report writer reads each straight back.

        ``cols`` is accepted and ignored. It is what the grid used to need, and
        keeping it in the signature means the several call sites that pass it did
        not all have to change at once; the canvas no longer has columns.
        """
        stored = dict(self.bridge.get("tile_geometry", {}) or {})
        # MIGRATION. A blob written by the grid build stores {x, y, w, h} in
        # CELLS. Those numbers are read as free-form fractions and pixels, they
        # are clamped rather than rejected, and the board silently rearranges
        # itself on the first open -- so they are converted here, once, using the
        # card height and gap of the moment. The converted map is written back by
        # the next _persist_geometry, so this costs one render, not every one.
        #
        # An explicit "free" marker means this board was already saved on the
        # free canvas, so the migration must never run on it -- that is what let
        # a full-width free chart (w=1, x=0) be misread as a one-column grid cell
        # and reset to a scrambled position. Only a MARKER-LESS blob (a genuine
        # legacy grid session) falls through to the heuristic, which now also
        # inspects y/h so even that path no longer misreads a free card.
        if (stored and stored.get(_MODE_KEY) not in _FREE_MODES
                and tile_geometry.is_grid_shaped(
                    {u: g for u, g in stored.items()
                     if u != _TITLE_UID and u != _MODE_KEY}, cols or 2)):
            stored = dict(tile_geometry.from_grid(
                {u: g for u, g in stored.items()
                 if u != _TITLE_UID and u != _MODE_KEY},
                cols or 2, self._card_height(), self._gap_px()), **{
                    u: g for u, g in stored.items()
                    if u == _TITLE_UID or u == _MODE_KEY})

        chart_uids = [c[0] for c in charts]
        # The title card lives in the CHART map's sibling -- it is not a chart and
        # it must not be dropped by the "is this chart still here" filter below,
        # which would delete its stored placement on the very next render and
        # make the heading jump back to the top every time anything moved.
        story_cards = [c for c in (self.bridge.get("story_cards", []) or [])
                       if isinstance(c, dict) and c.get("uid")]
        story_uids = [str(c["uid"]) for c in story_cards]
        story_uid_set = set(story_uids)
        story_map = {u: g for u, g in stored.items() if str(u) in story_uid_set}
        chart_map = {u: g for u, g in stored.items()
                     if _kpi_key(u) is None and u != _TITLE_UID
                     and _slicer_key(u) is None and str(u) not in story_uid_set
                     and not str(u).startswith("card_")}
        title_map = {u: g for u, g in stored.items() if u == _TITLE_UID}
        # Normalised on read as well as on write, so a blob written before the
        # two spellings were reconciled still lands on real tiles.
        # Safeguard: only treat bare digit keys as KPIs; ignore keys that
        # already carry a prefix (e.g. "slicer:" or "kpi:") to avoid
        # cross-contamination from mis-saved or mixed-format blobs.
        kpi_map = {}
        for u, g in stored.items():
            k = _kpi_key(u)
            if k is not None and u.isdigit() and not u.startswith("slicer:"):
                kpi_map[k] = g
        # Slicer tiles are keyed "slicer:<i>" from the overlay and "0", "1"...
        # in the blob, exactly like KPIs. They are peeled off BEFORE the chart
        # filter below, because a "slicer:0" key would otherwise be filed as a
        # chart uid, fail the "is this chart still here" check, and be dropped --
        # which is what made a slicer drag silently do nothing.
        # Namespacing safeguard: only pick keys that explicitly carry the "slicer:" prefix,
        # so that a bare digit "0"/"1" in old or corrupted blobs is never treated as a slicer.
        slicer_map = {}
        for u, g in stored.items():
            k = _slicer_key(u)
            if k is not None and u.startswith("slicer:"):
                slicer_map[k] = g
        # Drop anything whose block is gone. A restored arrangement naming a
        # deleted chart otherwise keeps contributing cells forever, so the saved
        # blob grows a little more on every session.
        chart_map = {u: g for u, g in chart_map.items() if u in chart_uids}
        kpi_map = {u: g for u, g in kpi_map.items()
                   if u.isdigit() and int(u) < len(kpis)}
        gap = self._gap_px()
        # The title band, resolved through the SAME helper the report writer
        # uses. On a board that has never had one, that shifts everything else
        # down by one band -- and because both sides call one function, the
        # canvas, the preview and the saved file shift by the same amount
        # instead of the file quietly disagreeing with the screen.
        # KPIs and slicers are BOTH keyed by a bare index internally ("0",
        # "1"). Merging them as-is collides on that key: **slicer_map overwrites
        # the KPI tile**, and the split below then files the merged "0" as a KPI
        # (_kpi_key("0")="0") while refusing it as a slicer
        # (_slicer_key("0")=None) -- so the KPI card adopts the slicer's
        # position and the slicer tile is lost, re-auto-placed at its default
        # slot on the NEXT regen. That is the whole "add a slicer and the other
        # cards glitch / the slicer snaps back" report. Namespacing both sides
        # for the merge makes the keys unique; ensure_title_band only shifts y
        # and never inspects the spelling, and the split below recovers both
        # under their bare keys.
        show_title = self._active_page_show_title()
        if show_title:
            merged, _title_g = tile_geometry.ensure_title_band(
                {**chart_map,
                 **story_map,
                 **{f"kpi:{k}": v for k, v in kpi_map.items()},
                 **{f"slicer:{k}": v for k, v in slicer_map.items()},
                 **title_map},
                # The title card is heading-only now (the timestamp moved to the
                # bottom-edge footer), so the band is sized for text alone -- the
                # show_meta argument is intentionally not passed through.
                height=tile_geometry.title_band_height(
                    self.bridge.get("ex_title_size",
                                    _STYLE_DEFAULTS["ex_title_size"]),
                    False),
                width=tile_geometry.best_fit_title_size(
                    self._effective_title_text(),
                    self.bridge.get("ex_title_size",
                                    _STYLE_DEFAULTS["ex_title_size"]),
                )[0],
                gap_px=gap)
            title_map = {_TITLE_UID: merged[_TITLE_UID]}
            floor = (float(title_map[_TITLE_UID]["y"])
                     + float(title_map[_TITLE_UID]["h"]) + gap)
        else:
            merged = {**chart_map,
                      **story_map,
                      **{f"kpi:{k}": v for k, v in kpi_map.items()},
                      **{f"slicer:{k}": v for k, v in slicer_map.items()}}
            title_map = {}
            floor = 0.0
        story_map = {u: g for u, g in merged.items() if u in story_uid_set}
        chart_map = {u: g for u, g in merged.items()
                     if _kpi_key(u) is None and _slicer_key(u) is None
                     and u != _TITLE_UID and u not in story_uid_set}
        kpi_map = {_kpi_key(u): g for u, g in merged.items()
                   if _kpi_key(u) is not None}
        slicer_map = {_slicer_key(u): g for u, g in merged.items()
                      if _slicer_key(u) is not None}
        # Slicers go FIRST, between the title and the KPIs. A filter control
        # belongs where the eye looks for it -- above the numbers it filters --
        # and at the KPI height (a compact card, not the 120px chart floor) rather than the
        # chart height, so a row of them does not push the board down.
        #
        # NEW slicers only. auto_place fills slots for wanted uids that have no
        # stored tile -- so passing ALL indices every render is fine UNLESS the
        # floors chain: floor was recomputed from the (ephemeral) slicer_map,
        # and the KPI/chart floors below shifted by a pixel each time, which
        # read as "every card drifts when I add a slicer". Placed slicers keep
        # their stored tiles; only the newcomer is wanted.
        slicer_defs = list(self.bridge.get("slicers", []) or [])
        slicer_map = {u: g for u, g in slicer_map.items()
                      if u.isdigit() and int(u) < len(slicer_defs)}
        if slicer_defs:
            wanted = [str(i) for i in range(len(slicer_defs))
                      if str(i) not in slicer_map]
            floor_before = floor
            if wanted:
                # Place new slicers against already-placed charts & KPIs so
                # a wrapped newcomer never lands underneath/overlapping a chart.
                occupied = {
                    **chart_map,
                    **{f"kpi:{k}": v for k, v in kpi_map.items()},
                    **{f"slicer:{k}": v for k, v in slicer_map.items()},
                }
                for w_key in wanted:
                    w_idx = int(w_key)
                    s_def = slicer_defs[w_idx] if 0 <= w_idx < len(slicer_defs) and isinstance(slicer_defs[w_idx], dict) else {}
                    s_spec = self._slicer_fit_spec(s_def)
                    def_w, def_h = tile_geometry.best_fit_slicer_size(
                        widget=s_spec["widget"],
                        label=s_spec["label"],
                        options=s_spec["options"],
                    )
                    placed = tile_geometry.auto_place(
                        [f"slicer:{w_key}"], occupied,
                        gap_px=gap, h=max(tile_geometry.SLICER_MIN_H, def_h),
                        min_h=tile_geometry.SLICER_MIN_H,
                        w=def_w, floor_px=floor)
                    occupied = placed
                    if f"slicer:{w_key}" in placed:
                        slicer_map[w_key] = placed[f"slicer:{w_key}"]
            floor = max(floor_before,
                        tile_geometry.canvas_height(slicer_map, gap))
        else:
            slicer_map = {}
        if kpis:
            for k_idx, k_def in enumerate(kpis):
                k_key = str(k_idx)
                if k_key in kpi_map:
                    continue
                k_spec = self._kpi_fit_spec(k_def if isinstance(k_def, dict) else {})
                kw, kh = tile_geometry.best_fit_kpi_size(
                    label=k_spec["label"],
                    value_text=k_spec["value_text"],
                    has_sparkline=k_spec["has_sparkline"],
                )
                kpi_map = tile_geometry.auto_place(
                    [k_key], kpi_map, gap_px=gap,
                    w=kw, h=kh,
                    min_h=tile_geometry.KPI_MIN_H,
                    min_w=tile_geometry.KPI_MIN_W, floor_px=floor)
        chart_map = tile_geometry.auto_place(
            chart_uids, chart_map, gap_px=gap, h=self._card_height(),
            floor_px=(tile_geometry.canvas_height(kpi_map, gap) if kpi_map
                      else floor))
        if story_uids:
            occupied_story = {
                **chart_map,
                **story_map,
                **{f"kpi:{k}": v for k, v in kpi_map.items()},
                **{f"slicer:{k}": v for k, v in slicer_map.items()},
            }
            for sc_uid in story_uids:
                if sc_uid not in story_map:
                    placed = tile_geometry.auto_place(
                        [sc_uid], occupied_story, gap_px=gap,
                        w=0.48, h=180.0, min_h=tile_geometry.STORY_MIN_H,
                        floor_px=floor,
                    )
                    occupied_story = placed
                    if sc_uid in placed:
                        story_map[sc_uid] = placed[sc_uid]
        chart_map.update(story_map)
        chart_map.update(title_map)
        self._slicer_geom = {
            k: tile_geometry.clamp(v, min_h=tile_geometry.SLICER_MIN_H)
            for k, v in slicer_map.items()
        }
        return (tile_geometry.clamp_all(chart_map),
                tile_geometry.clamp_all(kpi_map))

    def _schedule_draft_save(self) -> None:
        """Schedule a debounced draft save so layout/card edits persist promptly."""
        timer = getattr(self, "_draft_save_timer", None)
        if timer is not None:
            timer.start()

    def _flush_draft_save(self) -> None:
        """Persist current draft to SQLite if a user and data/charts exist."""
        try:
            bridge = getattr(self, "bridge", None)
            if bridge is None or not hasattr(bridge, "save_draft"):
                return
            user_id = bridge.get("user_id")
            if user_id and getattr(bridge, "is_dirty", False):
                bridge.save_draft()
        except Exception:
            log.debug("Debounced draft save skipped", exc_info=True)

    def _persist_geometry(self, chart_map: dict, kpi_map: dict,
                          cols: int = 2, *, regen: bool = True) -> None:
        """Store both maps in one blob and refresh the board."""
        slicer_map = getattr(self, "_slicer_geom", {}) or {}
        namespaced = {f"slicer:{k}": v for k, v in slicer_map.items()}
        blob = {**chart_map, **kpi_map, **namespaced, _MODE_KEY: _FREE_MODE}
        self.bridge.set("tile_geometry", blob)
        try:
            from services import page_state
            pid = str(self.bridge.get("active_page") or page_state.DEFAULT_PAGE_ID)
            pg = dict(self.bridge.get("page_geometry", {}) or {})
            pg[pid] = dict(blob)
            self.bridge.set("page_geometry", pg)
        except Exception:
            pass
        self.bridge.set("grid_cols_n", cols or 2)
        if regen:
            self._schedule_regen()

    def _shift_indexed_geometry_on_remove(self, kind: str, removed_index: int) -> None:
        """Shift stored geometry slots down by 1 when a KPI or slicer is deleted.

        Without shifting ``j > removed_index -> j - 1``, deleting card 0 caused
        card 1 (now at index 0) to inherit card 0's position and size while the
        last slot remained orphaned.
        """
        stored = dict(self.bridge.get("tile_geometry", {}) or {})
        if not stored:
            return
        if kind == "kpi":
            old_kpis: dict[int, dict] = {}
            cleaned = {}
            for k, v in stored.items():
                ks = str(k)
                kk = _kpi_key(ks)
                if kk is not None and not ks.startswith("slicer:"):
                    old_kpis[int(kk)] = v
                else:
                    cleaned[k] = v
            for idx_n, rect in sorted(old_kpis.items()):
                if idx_n < removed_index:
                    cleaned[str(idx_n)] = rect
                elif idx_n > removed_index:
                    cleaned[str(idx_n - 1)] = rect
            self.bridge.set("tile_geometry", cleaned)
        elif kind == "slicer":
            old_slicers: dict[int, dict] = {}
            cleaned = {}
            for k, v in stored.items():
                ks = str(k)
                sk = _slicer_key(ks)
                if sk is not None and ks.startswith("slicer:"):
                    old_slicers[int(sk)] = v
                else:
                    cleaned[k] = v
            new_slicer_geom = {}
            for idx_n, rect in sorted(old_slicers.items()):
                if idx_n < removed_index:
                    cleaned[f"slicer:{idx_n}"] = rect
                    new_slicer_geom[str(idx_n)] = rect
                elif idx_n > removed_index:
                    cleaned[f"slicer:{idx_n - 1}"] = rect
                    new_slicer_geom[str(idx_n - 1)] = rect
            # A slicer that is not in the blob YET (added this session, never
            # persisted) still lives in memory, so it is carried over too.
            # Without this the two maps disagreed and _persist_geometry then
            # wrote the memory copy back over the blob -- re-materialising the
            # slice that was just deleted, at an auto-placed slot, and reading
            # as "removing a slicer rearranged my cards".
            for key, rect in (getattr(self, "_slicer_geom", {}) or {}).items():
                key_s = str(key)
                try:
                    key_n = int(key_s)
                except (TypeError, ValueError):
                    continue
                if key_n > removed_index:
                    new_slicer_geom[str(key_n - 1)] = rect
                    cleaned[f"slicer:{key_n - 1}"] = rect
            self._slicer_geom = new_slicer_geom
            self.bridge.set("tile_geometry", cleaned)

    # -- KPI management -------------------------------------------------

    def _refresh_kpis(self) -> None:
        """Update KPI cards in place, avoiding a full dashboard rebuild."""
        self._sync_kpi_selector()
        if self._sync_kpis_live():
            return
        self._schedule_regen()

    def _sync_kpis_live(self) -> bool:
        """Patch KPI values/cards without reserializing the dataset or charts."""
        if not self.report_canvas.is_ready():
            return False
        kpis = list(self.bridge.get("kpis", []) or [])
        charts = self._active_page_charts()
        cols = int(self.bridge.get("grid_cols_n", 2) or 2)
        chart_map, kpi_map = self._current_geometry(charts, kpis, cols)
        self._persist_geometry(chart_map, kpi_map, cols, regen=False)
        try:
            from modules.report_data import payload_columns
            needed_cols = payload_columns({}, [], kpis)
            self._ensure_payload_columns_async(needed_cols)
        except Exception:
            log.debug("KPI payload column sync skipped", exc_info=True)
        kpis_json = json.dumps(kpis, ensure_ascii=False, separators=(",", ":"),
                               default=str, allow_nan=False)
        geometry_json = json.dumps(kpi_map, separators=(",", ":"),
                                   allow_nan=False)
        self.report_canvas.run_js(
            "window.__lytrizeSyncKpis&&window.__lytrizeSyncKpis("
            f"{kpis_json},{geometry_json});"
            "window.__lytrizeUpdateKpis&&window.__lytrizeUpdateKpis("
            f"{kpis_json});")
        self._apply_live_style()
        return True

    def _sync_kpi_selector(self) -> None:
        """Keep the left-panel KPI editor bound when present."""
        combo = getattr(self, "kpi_selector", None)
        if combo is None:
            return
        kpis = list(self.bridge.get("kpis", []) or [])
        current = combo.currentData()
        with block_signals(combo):
            combo.clear()
            for index, kpi in enumerate(kpis):
                label = str(kpi.get("label") or kpi.get("name") or f"KPI {index + 1}")
                value = str(kpi.get("value", "--"))
                combo.addItem(f"{label}: {value}", index)
            if current is not None:
                pos = combo.findData(current)
                if pos >= 0:
                    combo.setCurrentIndex(pos)
        btn = getattr(self, "btn_edit_kpi", None)
        if btn is not None:
            btn.setEnabled(combo.count() > 0)

    def _on_edit_selected_kpi(self) -> None:
        """Handle the edit selected kpi event."""
        combo = getattr(self, "kpi_selector", None)
        if combo is None:
            return
        index = combo.currentData()
        if index is not None:
            self._on_edit_kpi(int(index))

    # -- Board canvas Undo / Redo (r77) ------------------------------------

    def _record_board_undo(self, label: str = "Board edit", *, coalesce_key: Optional[str] = None) -> None:
        hist = getattr(self, "_board_history", None)
        if hist is None or hist.is_applying:
            return
        try:
            snap = capture_board_snapshot(self.bridge)
            hist.record(snap, label=label, coalesce_key=coalesce_key)
        except Exception as exc:
            log.debug("board_history record skipped: %s", exc)

    def _apply_board_snapshot(self, snap: dict, prev_snap: dict) -> None:
        from services import page_state

        def _restore() -> None:
            geom = copy.deepcopy(snap.get("tile_geometry") or {})
            self.bridge.set("tile_geometry", geom)
            pages_obj = snap.get("pages")
            if isinstance(pages_obj, dict):
                page_state.apply_to_bridge(self.bridge.set, pages_obj)
            self.bridge.set("kpis", copy.deepcopy(snap.get("kpis") or []))
            self.bridge.set("slicers", copy.deepcopy(snap.get("slicers") or []))
            self.bridge.set("chart_notes", copy.deepcopy(snap.get("chart_notes") or {}))
            charts_snap = snap.get("charts")
            if isinstance(charts_snap, list):
                rebuilt = []
                for item in charts_snap:
                    uid = item.get("uid")
                    if not uid:
                        continue
                    rebuilt.append((uid, item.get("title", ""), copy.deepcopy(item.get("model"))))
                    self.bridge.set(f"chart_type_{uid}", item.get("chart_type", ""))
                    self.bridge.set(f"chart_meta_{uid}", copy.deepcopy(item.get("chart_meta") or {}))
                self.bridge.set("charts", rebuilt)
            # Sync local slicer geometry mirror if present
            if hasattr(self, "_slicer_geom") and isinstance(self._slicer_geom, dict):
                self._slicer_geom.clear()
                for k, v in geom.items():
                    if str(k).startswith("slicer:") and isinstance(v, dict):
                        self._slicer_geom[str(k)[len("slicer:"):]] = dict(v)

        self._board_history.run_applying(_restore)
        if is_geometry_only_delta(prev_snap, snap) and hasattr(self.report_canvas, "run_js"):
            geom_json = json.dumps(snap.get("tile_geometry") or {})
            self.report_canvas.run_js(
                f"window.__lytrizeApplyGeometryMap && window.__lytrizeApplyGeometryMap({geom_json});"
            )
        else:
            if hasattr(self, "_refresh_page_tabs"):
                self._refresh_page_tabs()
            self._refresh_charts()

    def undo_board_step(self) -> Optional[str]:
        """Undo the latest board canvas layout or card edit. Returns step label or None."""
        hist = getattr(self, "_board_history", None)
        if hist is None or not hist.can_undo:
            return None
        current = capture_board_snapshot(self.bridge)
        target = hist.undo(current)
        if target is None:
            return None
        self._apply_board_snapshot(target, current)
        return str(target.get("_label") or "Board edit")

    def redo_board_step(self) -> Optional[str]:
        """Redo the most recently undone board canvas edit. Returns step label or None."""
        hist = getattr(self, "_board_history", None)
        if hist is None or not hist.can_redo:
            return None
        current = capture_board_snapshot(self.bridge)
        target = hist.redo(current)
        if target is None:
            return None
        self._apply_board_snapshot(target, current)
        return str(target.get("_label") or "Board edit")

    def _on_history_requested(self, direction: str) -> None:
        d = str(direction or "").strip().lower()
        if d == "undo":
            label = self.undo_board_step()
            msg = f"↩️ Undid {label}" if label else "Nothing to undo on board"
        elif d == "redo":
            label = self.redo_board_step()
            msg = f"↪️ Redid {label}" if label else "Nothing to redo on board"
        else:
            return
        if hasattr(self, "status_message"):
            self.status_message.emit(msg)

    # -- Canvas bridge: geometry -------------------------------------------

    def _on_canvas_geometry(self, uid: str, geom: dict) -> None:
        """A card was dragged or resized on the canvas.

        Persist only this object's clamped rectangle using its kind-appropriate
        minimum height (SLICER_MIN_H for slicers, TITLE_MIN_H for title, MIN_H
        for KPIs/charts).
        """
        self._record_board_undo("Move / resize card", coalesce_key=f"geom:{uid}")
        stored = dict(self.bridge.get("tile_geometry", {}) or {})
        slicer_key = _slicer_key(uid)
        kpi_uid = _kpi_key(uid)
        if slicer_key is not None:
            key = f"slicer:{slicer_key}"
            clamped = tile_geometry.clamp(geom, min_h=tile_geometry.SLICER_MIN_H)
            if not hasattr(self, "_slicer_geom") or self._slicer_geom is None:
                self._slicer_geom = {}
            self._slicer_geom[slicer_key] = clamped
        elif kpi_uid is not None:
            key = kpi_uid
            # KPI_MIN_H, not the chart floor. clamp() defaults to MIN_H (120),
            # but a KPI is a label and a number and the canvas already lets it
            # be dragged down to KPI_MIN_H (66). Persisting the drag at 120
            # meant every short KPI sprang back to chart height -- which the
            # user reads as "my resize was reset".
            clamped = tile_geometry.clamp(
                geom, min_h=tile_geometry.KPI_MIN_H, min_w=tile_geometry.KPI_MIN_W)
        elif str(uid) == _TITLE_UID:
            key = str(uid)
            clamped = tile_geometry.clamp(geom, min_h=tile_geometry.TITLE_MIN_H)
        elif str(uid).startswith("card_"):
            key = str(uid)
            clamped = tile_geometry.clamp(geom, min_h=tile_geometry.STORY_MIN_H)
        else:
            key = str(uid)
            clamped = tile_geometry.clamp(geom)
        stored[key] = clamped
        stored[_MODE_KEY] = _FREE_MODE
        self.bridge.set("tile_geometry", stored)
        try:
            from services import page_state
            pid = str(self.bridge.get("active_page") or page_state.DEFAULT_PAGE_ID)
            pg = dict(self.bridge.get("page_geometry", {}) or {})
            pg[pid] = dict(stored)
            self.bridge.set("page_geometry", pg)
        except Exception:
            pass
        self.bridge.set("grid_cols_n", int(self.bridge.get("grid_cols_n", 2) or 2))
        self._schedule_draft_save()
        return

    def _on_canvas_notes(self, uid: str, text: str) -> None:
        """Notes edited in place on the canvas; committed on blur."""
        if not uid:
            return
        self.bridge.set_note(uid, text)
        self._schedule_draft_save()
        uid_s = str(uid)
        sigs = getattr(self, "_rendered_fig_sigs", None)
        if (self.report_canvas.is_ready()
                and isinstance(sigs, dict)
                and uid_s in sigs):
            prev = sigs[uid_s]
            sigs[uid_s] = (prev[0], prev[1], str(text or ""), prev[3], prev[4])
            return
        self._schedule_regen()

    def _on_canvas_slicer(self, index: str, payload: str) -> None:
        """A slicer control was used; fold its selection into the slicer list.

        The payload is the WHOLE index's state -- every checked box, the
        low+high pair together -- so it REPLACES the selection rather than
        merging into it. Applying one box as a delta is how a click read as
        "filter to just this" in the first prototype.
        """
        import json

        from services.slicer_service import apply_selection
        try:
            idx = int(str(index))
        except (TypeError, ValueError):
            return
        slicers = list(self.bridge.get("slicers", []) or [])
        if not (0 <= idx < len(slicers)):
            return
        try:
            data = json.loads(payload or "{}")
        except (ValueError, TypeError):
            log.debug("_on_canvas_slicer: bad payload %r", payload)
            return
        if not isinstance(data, dict):
            return
        updated = dict(slicers[idx])
        for role, raw in data.items():
            updated = apply_selection(updated, str(role), raw)
        if updated == slicers[idx]:
            return
        slicers[idx] = updated
        self._write_slicers(slicers)
        self._refresh_slicer_count()
        if getattr(self, "_pushdown_mode", False):
            self._schedule_pushdown_slicers()

    def _schedule_pushdown_slicers(self) -> None:
        """Schedule pushdown slicers."""
        timer = getattr(self, "_pushdown_timer", None)
        if timer is not None:
            timer.start()
        else:
            self._run_pushdown_slicers()

    def _run_pushdown_slicers(self) -> None:
        """Run pushdown slicers."""
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready():
            return
        charts = self._active_page_charts()
        slicers = list(self.bridge.get("slicers", []) or [])
        cross_filters = dict(getattr(self, "_map_cross_filters", {}) or {})
        for src_uid, cf in cross_filters.items():
            if cf and cf.get("col") and cf.get("values"):
                cf_kind = str(cf.get("kind") or "in").lower()
                if cf_kind == "range":
                    lo_v = str(cf.get("low") or cf["values"][0])
                    hi_v = str(cf.get("high") or cf["values"][0])
                    if len(hi_v.strip()) == 10:
                        hi_v = f"{hi_v.strip()} 23:59:59"
                    slicers.append({
                        "uid": f"__cf_{src_uid}",
                        "column": cf["col"],
                        "kind": "range",
                        "widget": "slider",
                        "scope": "report",
                        "low": lo_v,
                        "high": hi_v,
                        "spec": {"kind": "range", "column": cf["col"], "low": lo_v, "high": hi_v},
                        "affect_kpis": True,
                        "exclude_target": str(src_uid),
                    })
                else:
                    slicers.append({
                        "uid": f"__cf_{src_uid}",
                        "column": cf["col"],
                        "kind": "in",
                        "widget": "list",
                        "scope": "report",
                        "values": list(cf["values"]),
                        "spec": {"kind": "in", "column": cf["col"], "values": list(cf["values"])},
                        "affect_kpis": True,
                        "exclude_target": str(src_uid),
                    })
        kpis = list(self.bridge.get("kpis", []) or [])
        recipes = {
            c[0]: r
            for c in charts
            for r in (self._chart_recipe(c[0]),)
            if c and r
        }
        meta_map = {c[0]: self.bridge.get_chart_meta(c[0]) for c in charts if c}
        notes = {c[0]: self.bridge.get_note(c[0]) for c in charts if c}
        dataset = self.bridge.polars_dataset(create_if_missing=False)
        df = self.bridge.df
        if dataset is None and _df_is_empty(df):
            return
        self._cancel_worker(getattr(self, "_pushdown_worker", None))
        tok = int(getattr(self, "_pushdown_token", 0)) + 1
        self._pushdown_token = tok
        from desktop.workers import SlicerPushdownWorker
        worker = SlicerPushdownWorker(
            tok,
            charts=charts,
            recipes=recipes,
            meta_map=meta_map,
            notes=notes,
            kpis=kpis,
            slicers=slicers,
            polars_dataset=dataset,
            df=df,
            data_model=getattr(self.bridge, "data_model", None),
            semantic_catalog=getattr(self.bridge, "semantic_catalog", None),
            total_rows=self._dataset_row_count(),
            parent=self,
        )
        worker.ready.connect(self._on_pushdown_ready)
        worker.finished.connect(worker.deleteLater)
        self._pushdown_worker = worker
        worker.start()

    def _on_pushdown_ready(self, token: int, result: dict) -> None:
        """Handle the pushdown ready event."""
        if token != getattr(self, "_pushdown_token", 0):
            return
        canvas = getattr(self, "report_canvas", None)
        if canvas is None or not canvas.is_ready() or not isinstance(result, dict):
            return
        encoded = json.dumps(
            result, ensure_ascii=False, separators=(",", ":"),
            default=str, allow_nan=False,
        )
        encoded = (encoded.replace("<", "\\u003c")
                   .replace("\u2028", "\\u2028")
                   .replace("\u2029", "\\u2029"))
        canvas.run_js(
            "window.__lytrizeApplyPushdown&&window.__lytrizeApplyPushdown("
            f"{encoded});"
        )
        # The loaded report owns the live filter engine. Its change listener
        # updates only affected ECharts instances and KPI values in-place; a
        # document rebuild here used to re-filter every recipe, serialize the
        # full embedded dataset, and reload WebEngine on every selection --
        # destroying the very dropdown the user was clicking ("whole canvas
        # reloads, controls unresponsive" report, 2026-11-24). Do NOT schedule
        # one from here. The bridge state above is retained for later
        # save/export/regeneration.

    def _on_canvas_action(self, uid: str, action: str) -> None:
        """A per-card button on the canvas was pressed.

        The buttons live inside the report now, so the page owns what they mean.
        """
        if uid == "__history__":
            self._on_history_requested(action)
            return
        if uid == "__injection__":
            # The in-place chart injection failed and cleaned itself up;
            # rebuild the document so the board shows the stored state.
            self._schedule_regen()
            return
        if not uid:
            return
        # The title card carries no action bar at all (see report_editor), so it
        # should never reach here -- but if it ever did, falling through would run
        # the CHART handlers against a uid that is not a chart, so "delete" would
        # try to remove a chart called "__title__".
        if uid == _TITLE_UID:
            return
        # Slicer cards carry their index in the uid ("slicer:0"), exactly as
        # KPI cards do, and they get their OWN dispatch for the same reason:
        # the slicer toolbar offers edit/move/remove/clear, none of which are
        # chart operations. Handling them here and RETURNING unconditionally is
        # the point -- an unrecognised slicer action must not fall through to
        # the chart handlers, which is how these buttons were dead before.
        slicer_key = _slicer_key(uid)
        if slicer_key is not None:
            index = int(slicer_key)
            if action == "slicer-delete":
                self._on_remove_slicer(index)
            elif action == "slicer-edit":
                self._on_edit_slicer(index)
            elif action == "slicer-up":
                self._on_move_slicer_up(index)
            elif action == "slicer-down":
                self._on_move_slicer_down(index)
            elif action == "slicer-clear":
                self._on_clear_slicer(index)
            else:
                log.debug("unhandled slicer action %r", action)
            return
        # KPI cards carry their index in the uid ("kpi:0"), so their actions are
        # dispatched to the KPI handlers by index rather than to the chart ones.
        kpi_uid = _kpi_key(uid)
        if kpi_uid is not None:
            index = int(kpi_uid)
            if action == "kpi-delete":
                self._record_board_undo("Remove KPI")
                self._on_remove_kpi(index)
            elif action == "kpi-up":
                self._on_move_kpi_up(index)
            elif action == "kpi-down":
                self._on_move_kpi_down(index)
            elif action == "kpi-edit":
                self._on_edit_kpi(index)
            return
        if str(uid).startswith("card_"):
            if action == "story-edit":
                self._on_edit_story_card(str(uid))
            elif action == "story-delete":
                self._record_board_undo("Remove story card")
                self._on_remove_story_card(str(uid))
            return
        if action == "delete":
            self._on_delete_chart(uid)
        elif action == "slicer-add":
            # The chart bar's "add slicer for this chart" button: same
            # pre-scoped dialog the Analysis page's card opens, so the user
            # never has to leave the board to filter the chart they are
            # looking at. Handled here (not routed to Analysis) precisely so
            # it does not navigate away.
            self._on_add_chart_slicer(uid)
        elif action == "open-analysis":
            self._open_chart_in_analysis(uid)
        elif str(action).startswith("map-cross-filter:"):
            try:
                cf_payload = json.loads(str(action)[len("map-cross-filter:"):])
            except Exception:
                cf_payload = {}
            cf_map = dict(getattr(self, "_map_cross_filters", {}) or {})
            vals = cf_payload.get("values") or []
            if vals and cf_payload.get("col"):
                entry = {"col": str(cf_payload["col"]), "values": [str(v) for v in vals]}
                if cf_payload.get("kind") == "range":
                    entry["kind"] = "range"
                    entry["low"] = str(cf_payload.get("low") or vals[0])
                    entry["high"] = str(cf_payload.get("high") or vals[0])
                cf_map[str(uid)] = entry
            else:
                cf_map.pop(str(uid), None)
            self._map_cross_filters = cf_map
            self._run_pushdown_slicers()
            return
        elif action == "note-style":
            # Per-card note styling. Handled HERE and returning, not routed to
            # the Analysis page: the note belongs to the board card, and this
            # dialog is what stores the per-uid override.
            self._open_note_style(uid)
        elif action in ("up", "down", "style", "notes"):
            # Stale document: the toolbar no longer emits these (see
            # report_editor), but a cached preview could. The chart's home
            # for all three is the Analysis page, so route there instead of
            # silently dropping the click.
            self._open_chart_in_analysis(uid)

    def _open_chart_style(self, uid: str) -> None:
        """Open the per-chart style controls for *uid*.

        Same panel the Analysis page uses, built here rather than reached
        through a ChartCard: the dashboard no longer owns Qt chart widgets, so
        there is no card left to hang the dialog off.
        """
        try:
            from desktop.widgets.chart_style_panel import ChartStylePanel
        except ImportError:
            from chart_style_panel import ChartStylePanel
        meta = dict(self.bridge.get_chart_meta(uid))
        style = dict(meta.get("display_options", {}))
        title = next((c[1] for c in self.bridge.get("charts", []) if c[0] == uid),
                     "Chart")
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Style - {title}")
        dialog.setMinimumWidth(340)
        box = QVBoxLayout(dialog)
        panel = ChartStylePanel(chart_type=self.bridge.get(f"chart_type_{uid}", ""),
                                style=style)

        def apply(new_style: dict) -> None:
            self._pending_style = (uid, dict(new_style))
            self._style_debounce.start()

        panel.style_changed.connect(apply)
        box.addWidget(panel)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.close)
        buttons.button(QDialogButtonBox.Close).clicked.connect(dialog.close)
        box.addWidget(buttons)
        dialog.exec()

    def _flush_pending_style(self) -> None:
        """Apply the queued per-chart style (no-op when nothing queued)."""
        pending = self._pending_style
        self._pending_style = None
        try:
            self._style_debounce.stop()
        except Exception:
            pass
        if not pending:
            return
        uid, style = pending
        self.bridge.set_chart_meta(uid, display_options=style)
        try:
            from services.polars_chart_service import apply_chart_model_display_options
            meta = dict(self.bridge.get_chart_meta(uid))
            layout = dict(meta.get("layout") or {})
            typography = dict(meta.get("typography") or {})
            for sk, lk in (("title", "title"), ("x_label", "x_label"), ("y_label", "y_label"),
                           ("show_legend", "show_legend"), ("legend_position", "legend_position"),
                           ("show_grid", "show_grid"), ("show_gridlines", "show_grid"),
                           ("bar_mode", "bar_mode"), ("bar_gap", "bar_gap"),
                           ("donut_hole", "donut_hole"), ("palette", "palette"),
                           ("show_value_labels", "show_value_labels"),
                           ("marker_size", "marker_size"), ("marker_opacity", "marker_opacity")):
                if sk in style and style[sk] is not None:
                    layout[lk] = style[sk]
            if "show_value_labels" in style and style["show_value_labels"] is not None:
                layout["primary_show_value_labels"] = style["show_value_labels"]
                layout["secondary_show_value_labels"] = style["show_value_labels"]
            for sk, tk in (("font_family", "family"), ("title_size", "header_size"),
                           ("title_font_size", "header_size"), ("axis_size", "axis_tick_size"),
                           ("font_size", "axis_tick_size"),
                           ("value_label_color", "value_label_color")):
                if sk in style and style[sk] is not None:
                    typography[tk] = style[sk]
            self.bridge.set_chart_meta(uid, layout=layout, typography=typography)
            charts = list(self.bridge.get("charts", []) or [])
            updated = False
            for idx_c, c in enumerate(charts):
                if c and c[0] == uid and isinstance(c[2], dict) and c[2].get("chart_type"):
                    new_model = apply_chart_model_display_options(
                        c[2], layout=layout, typography=typography)
                    new_title = str(layout.get("title") or c[1])
                    charts[idx_c] = (uid, new_title, new_model, *c[3:])
                    updated = True
                    break
            if updated:
                self.bridge.set("charts", charts)
        except Exception:
            log.debug("display_options -> ChartModel sync skipped", exc_info=True)
        self._schedule_regen()

    def flush_pending_style(self) -> None:
        """Apply the queued style immediately. Tests only; idempotent."""
        self._flush_pending_style()

    def _open_chart_in_analysis(self, uid: str) -> None:
        """Open *uid* in the Analysis page with its settings form bound.

        The dashboard owns no Qt chart widgets, so the Analysis page is the
        only surface that can edit a chart; the canvas pencil just gets the
        user there. The uid travels on the bridge (a "pending edit" key the
        Analysis page consumes in showEvent/refresh) because pages only talk
        through navigate_requested + bridge state -- there is no direct
        page-to-page call.
        """
        if not uid or uid == _TITLE_UID:
            return
        if self.bridge.get(f"chart_type_{uid}", ""):
            self.bridge.set("_pending_edit_chart", uid)
        self.navigate_requested.emit("analysis")

    def _focus_notes(self, uid: str) -> None:
        """Put the caret in a card's notes box inside the canvas.

        Done with a querySelector + focus() rather than a Qt widget because the
        notes editor is now the report's own contenteditable.
        """
        escaped = str(uid).replace("\\", "\\\\").replace('"', '\\"')
        self.report_canvas.run_js(
            "(function(){var el=document.querySelector("
            f"'.chart-card[data-uid=\"{escaped}\"] .notes');"
            "if(el){el.focus();"
            "var r=document.createRange();r.selectNodeContents(el);"
            "var s=getSelection();s.removeAllRanges();s.addRange(r);}})();")

    def _open_note_style(self, uid: str) -> None:
        """Per-chart NOTE styling for *uid* (background / transparent / ink).

        Notes styling used to be board-wide only, so there was no way to style
        one chart's note. The override is stored per uid and applied after the
        global pass, in both the live canvas and the exported file.
        """
        try:
            from desktop.widgets.chart_style_panel import NoteStylePanel
        except ImportError:
            from chart_style_panel import NoteStylePanel
        styles = dict(self.bridge.get("ex_chart_note_styles", {}) or {})
        title = next((c[1] for c in self.bridge.get("charts", []) if c[0] == uid),
                     "Chart")
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Note style - {title}")
        dialog.setMinimumWidth(320)
        box = QVBoxLayout(dialog)
        panel = NoteStylePanel(style=dict(styles.get(str(uid)) or {}))

        def apply(payload: dict) -> None:
            merged = dict(self.bridge.get("ex_chart_note_styles", {}) or {})
            merged[str(uid)] = dict(payload)
            self.bridge.set("ex_chart_note_styles", merged)
            self._schedule_regen()

        panel.note_style_changed.connect(apply)
        box.addWidget(panel)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.close)
        buttons.button(QDialogButtonBox.Close).clicked.connect(dialog.close)
        box.addWidget(buttons)
        dialog.exec()

    def _on_mode_toggled(self, preview: bool) -> None:
        """Edit board <-> Preview.

        preview=True HIDES the editing chrome. Nothing is re-rendered: the canvas
        toggles one CSS class on the report document, so what Preview shows is
        literally the exported file.
        """
        self.report_canvas.set_editing(not preview)
        self.btn_tidy.setEnabled(not preview)
        self.btn_mode.setText("Exit Preview" if preview else "Preview")
        self._sync_tab_bar_placement(preview=preview)

    def _on_add_kpi(self) -> None:
        """Open the type-driven KPI form and append the card it produces.

        The old dialog was three fixed fields (column / aggregation / label), so
        only Sum, Average, Count, Min and Max were reachable and a card could
        not be edited once added. Both are handled by ``KpiDialog`` +
        ``kpi_service``; this method is now just the dialog host.
        """
        df = self.bridge.df
        if _df_is_empty(df):
            QMessageBox.warning(self, "No Data",
                                "Load a dataset before adding KPIs.")
            return
        data_model = getattr(self.bridge, "data_model", None)
        kpi_base_table = None
        kpi_df = df
        calc_data = self.bridge.polars_dataset(create_if_missing=False)
        if data_model is not None and getattr(data_model, "tables", None):
            kpi_base_table = str(
                self.bridge.get("active_model_table") or data_model.default_table or ""
            )
            if kpi_base_table in data_model.tables:
                try:
                    kpi_df = data_model.build_analysis_frame(
                        kpi_base_table, include_lookup_dims=True
                    )
                    calc_data = None
                except Exception:
                    kpi_df = df
        dialog = KpiDialog(
            kpi_df, parent=self,
            calculation_data=calc_data,
            data_model=getattr(self.bridge, "data_model", None),
            semantic_catalog=getattr(self.bridge, "semantic_catalog", None))
        if dialog.exec() != QDialog.Accepted:
            return
        kpi = dialog.result_kpi()
        if kpi_base_table and isinstance(kpi, dict):
            recipe = kpi.get("_recipe")
            if isinstance(recipe, dict):
                recipe["base_table"] = kpi_base_table
            else:
                kpi["base_table"] = kpi_base_table
        if str(kpi.get("value", "")).startswith("Err:"):
            # Adding a card that is already broken helps nobody; the form's own
            # preview showed the same error before OK was pressed.
            QMessageBox.warning(self, "KPI Error",
                                f"{kpi['value']}\n\nPick a different column "
                                "or type.")
            return
        kpis = list(self.bridge.get("kpis", []))
        new_index = len(kpis)
        kpis.append(kpi)
        self.bridge.set("kpis", kpis)
        self._refresh_kpis()
        # A new card is auto-placed where it will not overlap, which on a busy
        # board is often under something else -- and it looked exactly like
        # every other card, so there was no way to tell which one had just
        # appeared. Outline it, label it "just added" for a few seconds and
        # select it, so it can be seen and picked up straight away.
        self._reveal_new_card(f'.kpi-card[data-kpi="{new_index}"]', always=True)

    def _reveal_new_card(self, selector: str, *, always: bool = False) -> None:
        """Draw the eye to a card the user has just created.

        The reveal is ALSO remembered on the canvas. Adding a card triggers a
        rebuild (the new card's columns are fetched off-thread, then the whole
        document is replaced), and a highlight applied to the old document
        disappears with it -- so the card looked like every other card again
        within half a second. The canvas re-applies it on the next load.
        """
        try:
            canvas = self.report_canvas
            # Worth re-applying only when a rebuild may follow: a slicer whose
            # render is already live has nothing to survive.
            if always or not canvas.is_ready():
                canvas.remember_reveal(selector)
            canvas.run_js(
                "window.__lytrizeRevealNew&&window.__lytrizeRevealNew("
                f"{selector!r});")
        except Exception:
            log.debug("could not reveal %s", selector, exc_info=True)

    def _on_edit_kpi(self, index: int) -> None:
        """Re-open an existing card on the form and store the result.

        A card with no ``_recipe`` (saved by the old dialog) is recomputed from
        the current dataset using a type inferred from its label, so editing
        upgrades it to a proper card rather than resetting it.
        """
        kpis = list(self.bridge.get("kpis", []))
        if not (0 <= index < len(kpis)):
            return
        df = self.bridge.df
        if _df_is_empty(df):
            QMessageBox.warning(self, "No Data",
                                "Load a dataset before editing KPIs.")
            return
        dialog = KpiDialog(
            df, parent=self, existing=kpis[index],
            calculation_data=self.bridge.polars_dataset(create_if_missing=False),
            data_model=getattr(self.bridge, "data_model", None),
            semantic_catalog=getattr(self.bridge, "semantic_catalog", None))
        if dialog.exec() != QDialog.Accepted:
            return
        updated = dialog.result_kpi()
        if str(updated.get("value", "")).startswith("Err:"):
            QMessageBox.warning(self, "KPI Error",
                                f"{updated['value']}\n\nPick a different "
                                "column or type.")
            return
        kpis[index] = updated
        self.bridge.set("kpis", kpis)
        self._refresh_kpis()


    def _on_remove_kpi(self, index: int) -> None:
        """Handle the remove kpi event."""
        kpis = list(self.bridge.get("kpis", []))
        if 0 <= index < len(kpis):
            kpis.pop(index)
            self._shift_indexed_geometry_on_remove("kpi", index)
            self.bridge.set("kpis", kpis)
            self._refresh_kpis()

    def _on_move_kpi_up(self, index: int) -> None:
        """Move a KPI earlier via its arrow button.

        The lower bound is ``0 < index``, NOT ``0 <= index``: index 0 has no
        neighbour above it, and allowing it makes ``kpis[index - 1]`` wrap to
        ``kpis[-1]`` -- so the "move up" on the FIRST card silently swaps it
        with the LAST one.
        """
        kpis = list(self.bridge.get("kpis", []))
        if 0 < index < len(kpis):
            kpis[index - 1], kpis[index] = kpis[index], kpis[index - 1]
            self.bridge.set("kpis", kpis)
            self._swap_kpi_tiles(index - 1, index)
            self._refresh_kpis()

    def _on_move_kpi_down(self, index: int) -> None:
        """Handle the move kpi down event."""
        kpis = list(self.bridge.get("kpis", []))
        if 0 <= index < len(kpis) - 1:
            kpis[index], kpis[index + 1] = kpis[index + 1], kpis[index]
            self.bridge.set("kpis", kpis)
            self._swap_kpi_tiles(index, index + 1)
            self._refresh_kpis()

    def _swap_kpi_tiles(self, i: int, j: int) -> None:
        """Trade the placements of two KPI cards.

        Reordering the KPI LIST alone is not enough any more. KPI cards are
        absolutely positioned now, so which card sits where is decided by its
        geometry, not by its position in the list -- reordering the list and
        leaving the tiles alone makes the arrow buttons do nothing visible at
        all, which is the same "the control is decorative" bug as the handles.
        """
        cols = int(self.bridge.get("grid_cols_n", 2))
        chart_map, kpi_map = self._current_geometry(
            self.bridge.get("charts", []), self.bridge.get("kpis", []), cols)
        a, b = str(i), str(j)
        if a not in kpi_map or b not in kpi_map:
            return
        kpi_map[a], kpi_map[b] = kpi_map[b], kpi_map[a]
        self._persist_geometry(chart_map, kpi_map, cols, regen=False)

    # -- Slicer management -------------------------------------------------

    def _set_slicers(self, slicers: list) -> None:
        """Store definitions, patch supported controls live, then fall back.

        List and dropdown card changes need no chart rebuild: the embedded
        worker already owns the data and can derive the new options off the UI
        thread. Other widgets keep the existing background-render fallback.
        """
        self._write_slicers(slicers)
        self._refresh_slicer_count()
        if self._sync_slicers_live():
            if getattr(self, "_pushdown_mode", False):
                self._schedule_pushdown_slicers()
            return
        self._schedule_regen()

    @staticmethod
    def _slicer_signature(slicers: list) -> str:
        """Perform slicer signature."""
        return json.dumps(slicers or [], sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), default=str)

    def _write_slicers(self, slicers: list) -> None:
        """Write local slicer state without triggering a duplicate rebuild."""
        normalized = list(slicers or [])
        # SessionBridge notifies the generic state listener for every write.
        # Record the exact state before publishing it; this prevents a local
        # control change from being mistaken for an external card edit.
        self._slicer_state_signature = self._slicer_signature(normalized)
        self.bridge.set("slicers", normalized)

    def _sync_slicers_live(self) -> bool:
        """Patch every supported slicer widget and its filter metadata in place.

        Any failure -- a bad dataset reference, a non-finite bound, a JSON
        serialisation error, anything at all -- is logged and reported as
        False so the caller falls back to a full rebuild. Before this guard,
        one exception here aborted the call chain without scheduling a rebuild
        and the slicer simply never appeared, with no error anywhere.
        """
        try:
            return self._sync_slicers_live_inner()
        except Exception:
            log.exception("live slicer sync failed; falling back to a full rebuild")
            return False

    def _sync_slicers_live_inner(self) -> bool:
        """Implementation of :meth:`_sync_slicers_live` (see its docstring)."""
        import polars as pl
        if not self.report_canvas.is_ready():
            return False
        if not getattr(self, "_rendered_has_live", False) and self._dataset_row_count() > 0:
            return False
        slicers = list(self.bridge.get("slicers", []) or [])
        charts = self._active_page_charts()
        kpis = self.bridge.get("kpis", []) or []
        cols = int(self.bridge.get("grid_cols_n", 2) or 2)
        chart_map, kpi_map = self._current_geometry(charts, kpis, cols)
        slicer_geometry = dict(getattr(self, "_slicer_geom", {}) or {})
        self._persist_geometry(chart_map, kpi_map, cols, regen=False)
        enriched = self._enriched_slicer_defs(slicers)
        definitions = []
        dataset = self.bridge.polars_dataset(create_if_missing=False)
        df = self.bridge.df
        from services.filter_service import distinct_values
        for index, source in enumerate(enriched):
            slicer = dict(source or {})
            spec = dict(slicer.get("spec") or {})
            widget = str(slicer.get("widget") or "").lower()
            if widget in ("list", "dropdown", "search") and not spec.get("options"):
                col_name = slicer.get("column")
                try:
                    if dataset is not None and col_name in dataset.schema:
                        candidates = distinct_values(dataset, col_name, limit=500)
                        spec["options"] = [{"value": str(v), "label": str(v)} for v in candidates]
                    elif df is not None:
                        spec["options"] = [{"value": str(value), "label": str(value)}
                                           for value in distinct_values(df, col_name, limit=500)]
                except Exception:
                    log.debug("could not build options for slicer on %s", col_name, exc_info=True)
            slicer["spec"] = spec
            definitions.append(dict(slicer, index=index))
        try:
            from modules.report_data import payload_columns
            needed_cols = payload_columns({}, slicers, [])
            self._ensure_payload_columns_async(needed_cols)
        except Exception:
            log.debug("slicer payload column sync skipped", exc_info=True)
        definition_json = json.dumps(
            definitions, ensure_ascii=False, separators=(",", ":"),
            default=str, allow_nan=False)
        geometry_json = json.dumps(
            slicer_geometry, separators=(",", ":"), allow_nan=False)
        self.report_canvas.run_js(
            "window.__lytrizeSyncSlicers&&window.__lytrizeSyncSlicers("
            f"{definition_json},{geometry_json});"
            "window.__lytrizeUpdateSlicers&&window.__lytrizeUpdateSlicers("
            f"{definition_json});")
        self._apply_live_style()
        return True

    def _refresh_slicer_count(self) -> None:
        """Keep the panel's count honest.

        Counted from ``slicer_is_active`` rather than from the list length: a
        slicer that is present but has nothing ticked is not filtering, and
        saying "2 slicers" when neither is doing anything would imply the board
        is already narrowed.
        """
        if not getattr(self, "slicer_count", None):
            return
        from services.slicer_service import slicer_is_active

        slicers = self.bridge.get("slicers", []) or []
        active = sum(1 for s in slicers
                     if isinstance(s, dict) and slicer_is_active(s))
        if not slicers:
            self.slicer_count.setText("No slicers yet.")
        elif active:
            self.slicer_count.setText(
                f"{len(slicers)} slicer(s) — {active} filtering")
        else:
            self.slicer_count.setText(
                f"{len(slicers)} slicer(s) — none filtering")

    # -- Standalone Story / Visual Card management -------------------------

    def _refresh_story_ui(self) -> None:
        """Refresh story ui."""
        cards = [c for c in (self.bridge.get("story_cards", []) or [])
                 if isinstance(c, dict) and c.get("uid")]
        lbl = getattr(self, "story_count", None)
        if lbl is not None:
            lbl.setText(
                f"{len(cards)} card(s) on this page" if cards else "No story cards yet."
            )
        combo = getattr(self, "story_selector", None)
        if combo is None:
            return
        prev = combo.currentData()
        with block_signals(combo):
            combo.clear()
            for idx, c in enumerate(cards):
                title = str(c.get("title") or "").strip()
                body = str(c.get("text") or "").strip().splitlines()[0] if str(c.get("text") or "").strip() else ""
                has_img = bool(c.get("image_uri") or c.get("data_uri"))
                tag = title or (body[:28] if body else ("Image Card" if has_img else f"Card {idx + 1}"))
                combo.addItem(tag, str(c["uid"]))
            if prev:
                pos = combo.findData(prev)
                if pos >= 0:
                    combo.setCurrentIndex(pos)
        for btn_attr in ("btn_edit_story", "btn_rm_story"):
            btn = getattr(self, btn_attr, None)
            if btn is not None:
                btn.setEnabled(combo.count() > 0)

    def _sync_stories_live(self) -> bool:
        """Synchronize stories live."""
        try:
            canvas = getattr(self, "report_canvas", None)
            if canvas is None or not canvas.is_ready():
                return False
            from modules.echarts_export import story_tile_html
            cards = [c for c in (self.bridge.get("story_cards", []) or [])
                     if isinstance(c, dict) and c.get("uid")]
            charts = self._active_page_charts()
            kpis = self.bridge.get("kpis", []) or []
            cols = int(self.bridge.get("grid_cols_n", 2) or 2)
            chart_map, kpi_map = self._current_geometry(charts, kpis, cols)
            self._persist_geometry(chart_map, kpi_map, cols, regen=False)
            style = self._export_style_dict()
            text_color = str(style.get("ex_text") or "#f5f7ff")
            items = []
            geom_out = {}
            for idx, card in enumerate(cards):
                uid = str(card["uid"])
                g = dict(chart_map.get(uid) or {"x": 0.0, "y": 120.0, "w": 0.48, "h": 180.0})
                geom_out[uid] = g
                items.append({
                    "uid": uid,
                    "html": story_tile_html(
                        card, g, text_color=text_color, z_index=120 + idx,
                        card_bg=str(self.bridge.get("ex_card", _STYLE_DEFAULTS["ex_card"])),
                    ),
                })
            canvas.run_js(
                "window.__lytrizeSyncStories&&window.__lytrizeSyncStories("
                f"{json.dumps(items, ensure_ascii=False)},{json.dumps(geom_out)});"
            )
            return True
        except Exception:
            log.debug("live story sync failed; falling back to regen", exc_info=True)
            return False

    def _set_story_cards(self, cards: list[dict], *, new_uid: str = "") -> None:
        """Set story cards."""
        self.bridge.set("story_cards", list(cards or []))
        self._refresh_story_ui()
        self._schedule_draft_save()
        if self._sync_stories_live():
            if new_uid:
                self._reveal_new_card(f'.story-card[data-uid="{new_uid}"]', always=True)
            return
        self._schedule_regen()

    def _on_add_story_card(self) -> None:
        """Handle the add story card event."""
        from desktop.widgets.story_card_dialog import StoryCardDialog

        dlg = StoryCardDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        card = dlg.result_card()
        cards = [dict(c) for c in (self.bridge.get("story_cards", []) or []) if isinstance(c, dict)]
        cards.append(card)
        self._set_story_cards(cards, new_uid=str(card["uid"]))

    def _on_edit_selected_story_card(self) -> None:
        """Handle the edit selected story card event."""
        combo = getattr(self, "story_selector", None)
        if combo is None:
            return
        uid = combo.currentData()
        if uid:
            self._on_edit_story_card(str(uid))

    def _on_edit_story_card(self, uid: str) -> None:
        """Handle the edit story card event."""
        from desktop.widgets.story_card_dialog import StoryCardDialog

        cards = [dict(c) for c in (self.bridge.get("story_cards", []) or []) if isinstance(c, dict)]
        idx = next((i for i, c in enumerate(cards) if str(c.get("uid")) == str(uid)), -1)
        if idx < 0:
            return
        dlg = StoryCardDialog(self, existing=cards[idx])
        if dlg.exec() != QDialog.Accepted:
            return
        updated = dlg.result_card()
        updated["uid"] = str(uid)
        cards[idx] = updated
        self._set_story_cards(cards)

    def _on_remove_selected_story_card(self) -> None:
        """Handle the remove selected story card event."""
        combo = getattr(self, "story_selector", None)
        if combo is None:
            return
        uid = combo.currentData()
        if uid:
            self._on_remove_story_card(str(uid))

    def _on_remove_story_card(self, uid: str) -> None:
        """Handle the remove story card event."""
        cards = [dict(c) for c in (self.bridge.get("story_cards", []) or [])
                 if isinstance(c, dict) and str(c.get("uid")) != str(uid)]
        stored = dict(self.bridge.get("tile_geometry", {}) or {})
        if str(uid) in stored:
            stored.pop(str(uid), None)
            self.bridge.set("tile_geometry", stored)
        self._set_story_cards(cards)

    def _on_add_slicer(self) -> None:
        """Open the slicer form and append the card it produces."""
        df = self.bridge.df
        if _df_is_empty(df):
            QMessageBox.warning(self, "No Data",
                                "Load a dataset before adding slicers.")
            return
        from desktop.widgets.slicer_dialog import SlicerDialog

        charts = self.bridge.get("charts", [])
        data_model = getattr(self.bridge, "data_model", None)
        slicer_df = df
        if data_model is not None and getattr(data_model, "tables", None):
            try:
                base_tbl = str(
                    self.bridge.get("active_model_table") or data_model.default_table or ""
                )
                slicer_df = data_model.build_analysis_frame(
                    base_tbl, include_lookup_dims=True
                )
            except Exception:
                slicer_df = df
        dialog = SlicerDialog(
            slicer_df, parent=self, charts=charts,
            # Recipes drive the dialog's live "Affects N of M charts" line --
            # computed with the same affected_charts() the recompute path
            # uses, so the promise matches the behaviour.
            recipes={c[0]: self.bridge.get_chart_meta(c[0])
                     for c in charts})
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            slicer = dialog.result_slicer()
            if data_model is not None and isinstance(slicer, dict):
                tbl, _raw = data_model.find_column_table(str(slicer.get("column") or ""))
                if tbl:
                    slicer["table"] = tbl
        except ValueError as exc:
            # make_slicer refuses an unknown widget and a chart-scoped slicer
            # with no target. Both are form errors, so they are shown as such
            # rather than dropped: a swallowed slicer looks like the button did
            # nothing, which is the very bug this feature is here to fix.
            QMessageBox.warning(self, "Slicer", str(exc))
            return
        if isinstance(slicer, dict) and not slicer.get("page"):
            from services import page_state as _ps
            slicer["page"] = str(self.bridge.get("active_page") or _ps.DEFAULT_PAGE_ID)
        slicers = list(self.bridge.get("slicers", []) or [])
        new_index = len(slicers)
        slicers.append(slicer)
        self._set_slicers(slicers)
        # Same reason as a new KPI: a slicer lands wherever it will not
        # overlap, which is not where the user is looking.
        self._reveal_new_card(f'.slicer-card[data-slicer="{new_index}"]',
                              always=True)

    def _on_add_chart_slicer(self, uid: str) -> None:
        """Open the slicer form pre-scoped to a single chart.

        The per-chart entry point, reachable from the chart bar's ``slicer-add``
        button. It is the same dialog ``_on_add_slicer`` opens, but born on
        "One chart" with this chart already selected -- so the scope decision is
        made right where the user is looking at the chart. Mirrors the Analysis
        page's identically named handler; both store through the bridge, so
        whichever surface creates the slicer, the board rebuilds the same way.
        """
        df = self.bridge.df
        if _df_is_empty(df):
            QMessageBox.warning(self, "No Data",
                                "Load a dataset before adding slicers.")
            return
        from desktop.widgets.slicer_dialog import SlicerDialog

        charts = self.bridge.get("charts", [])
        # Recipes drive the dialog's live "Affects N of M charts" line with the
        # same affected_charts() the recompute path uses, so the hint cannot
        # drift from behaviour. Passed even though the scope is fixed to this
        # chart, so the dialog has no chart-type-specific blind spot.
        recipes = {c[0]: self.bridge.get_chart_meta(c[0]) for c in charts}
        data_model = getattr(self.bridge, "data_model", None)
        slicer_df = df
        if data_model is not None and getattr(data_model, "tables", None):
            try:
                chart_base = str(
                    (recipes.get(uid) or {}).get("base_table")
                    or data_model.default_table
                    or ""
                )
                slicer_df = data_model.build_analysis_frame(
                    chart_base, include_lookup_dims=True
                )
            except Exception:
                slicer_df = df
        dialog = SlicerDialog(slicer_df, parent=self, charts=charts, recipes=recipes,
                              preset_scope="One chart", preset_target=uid)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            slicer = dialog.result_slicer()
            if data_model is not None and isinstance(slicer, dict):
                tbl, _raw = data_model.find_column_table(str(slicer.get("column") or ""))
                if tbl:
                    slicer["table"] = tbl
        except ValueError as exc:
            # make_slicer refuses a chart-scoped slicer with no target; shown as
            # the form error it is rather than swallowed, because a dropped
            # slicer looks exactly like a dead button.
            QMessageBox.warning(self, "Slicer", str(exc))
            return
        if isinstance(slicer, dict) and not slicer.get("page"):
            from services import page_state as _ps
            chart_pages = dict(self.bridge.get("chart_pages", {}) or {})
            owner_page = str(chart_pages.get(str(uid)) or "")
            slicer["page"] = owner_page or str(self.bridge.get("active_page") or _ps.DEFAULT_PAGE_ID)
        slicers = list(self.bridge.get("slicers", []) or [])
        new_index = len(slicers)
        slicers.append(slicer)
        self._set_slicers(slicers)
        # Same reason as a new KPI: a slicer lands wherever it will not
        # overlap, which is not where the user is looking.
        self._reveal_new_card(f'.slicer-card[data-slicer="{new_index}"]',
                              always=True)

    def _on_edit_slicer(self, index: int) -> None:
        """Re-open an existing slicer and store the result."""
        slicers = list(self.bridge.get("slicers", []) or [])
        if not (0 <= index < len(slicers)):
            return
        df = self.bridge.df
        if _df_is_empty(df):
            QMessageBox.warning(self, "No Data",
                                "Load a dataset before editing slicers.")
            return
        from desktop.widgets.slicer_dialog import SlicerDialog

        charts = self.bridge.get("charts", [])
        recipes = {c[0]: self.bridge.get_chart_meta(c[0]) for c in charts}
        existing = slicers[index]
        data_model = getattr(self.bridge, "data_model", None)
        slicer_df = df
        if data_model is not None and getattr(data_model, "tables", None):
            try:
                target_chart_tbl = ""
                if str(existing.get("scope") or "").lower() == "chart" and existing.get("target"):
                    target_chart_tbl = str(
                        (recipes.get(str(existing.get("target"))) or {}).get("base_table") or ""
                    )
                hub_tbl = str(
                    target_chart_tbl
                    or existing.get("table")
                    or data_model.default_table
                    or self.bridge.get("active_model_table")
                    or ""
                )
                if hub_tbl not in data_model.tables:
                    hub_tbl = next(iter(data_model.tables.keys()), "")
                slicer_df = data_model.build_analysis_frame(
                    hub_tbl, include_lookup_dims=True
                )
                existing_col = str(existing.get("column") or "")
                existing_tbl = str(existing.get("table") or "")
                if (
                    existing_col
                    and existing_col not in slicer_df.columns
                    and existing_tbl in data_model.tables
                    and existing_tbl != hub_tbl
                ):
                    slicer_df = data_model.build_analysis_frame(
                        existing_tbl, include_lookup_dims=True
                    )
            except Exception:
                slicer_df = df
        dialog = SlicerDialog(
            slicer_df, parent=self, charts=charts,
            recipes=recipes,
            existing=existing)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            updated = dialog.result_slicer()
            if data_model is not None and isinstance(updated, dict):
                tbl, _raw = data_model.find_column_table(
                    str(updated.get("column") or "")
                )
                if tbl:
                    updated["table"] = tbl
                else:
                    updated.pop("table", None)
        except ValueError as exc:
            QMessageBox.warning(self, "Slicer", str(exc))
            return
        # The uid is preserved so anything already holding a reference to this
        # slicer -- and the card's identity across a re-render -- survives the
        # edit. A fresh uid would read as delete-then-add to every observer.
        updated["uid"] = existing.get("uid") or updated["uid"]
        slicers[index] = updated
        self._set_slicers(slicers)

    def _on_remove_slicer(self, index: int) -> None:
        """Delete a slicer and shift remaining slicer geometry slots."""
        self._record_board_undo("Remove slicer")
        slicers = list(self.bridge.get("slicers", []) or [])
        if 0 <= index < len(slicers):
            slicers.pop(index)
            self._shift_indexed_geometry_on_remove("slicer", index)
            self._set_slicers(slicers)

    def _on_clear_slicer(self, index: int) -> None:
        """Empty a slicer's SELECTION without removing the card.

        Clearing empties the selection, not the slicer -- the control stays on
        the board so the user can pick again. Zeroing the spec rather than
        deleting the card is the difference between "nothing is filtering" and
        "no rows match", and only the first is what they asked for.
        """
        slicers = list(self.bridge.get("slicers", []) or [])
        if not (0 <= index < len(slicers)):
            return
        slicer = dict(slicers[index])
        spec = dict(slicer.get("spec") or {})
        kind = str(spec.get("kind") or slicer.get("kind") or "")
        if kind in ("in", "not_in"):
            spec["values"] = []
        elif kind == "range":
            # Cleared back to "no constraint", so the slider returns to its
            # full span rather than to a zero-width one.
            spec["low"] = None
            spec["high"] = None
        elif kind == "search":
            spec["value"] = None
        slicer["spec"] = spec
        slicers[index] = slicer
        self._set_slicers(slicers)
        if getattr(self, "_pushdown_mode", False):
            self._schedule_pushdown_slicers()

    def _on_move_slicer_up(self, index: int) -> None:
        """Move a slicer earlier -- list AND tile together."""
        slicers = list(self.bridge.get("slicers", []) or [])
        if 0 < index < len(slicers):
            slicers[index - 1], slicers[index] = slicers[index], slicers[index - 1]
            self._write_slicers(slicers)
            self._swap_slicer_tiles(index - 1, index)
            self._refresh_slicer_count()
            if not self._sync_slicers_live():
                self._schedule_regen()

    def _on_move_slicer_down(self, index: int) -> None:
        """Handle the move slicer down event."""
        slicers = list(self.bridge.get("slicers", []) or [])
        if 0 <= index < len(slicers) - 1:
            slicers[index], slicers[index + 1] = slicers[index + 1], slicers[index]
            self._write_slicers(slicers)
            self._swap_slicer_tiles(index, index + 1)
            self._refresh_slicer_count()
            if not self._sync_slicers_live():
                self._schedule_regen()

    def _swap_slicer_tiles(self, i: int, j: int) -> None:
        """Trade the placements of two slicer cards.

        Reordering the list alone does nothing visible: slicer tiles are
        absolutely positioned and keyed by index, so which card sits where is
        decided by the geometry rather than by the list order. Leaving the
        tiles alone makes the arrow buttons appear broken -- the same "the
        control is decorative" bug ``_swap_kpi_tiles`` documents for KPIs.
        """
        cols = int(self.bridge.get("grid_cols_n", 2))
        chart_map, kpi_map = self._current_geometry(
            self.bridge.get("charts", []), self.bridge.get("kpis", []), cols)
        geom = getattr(self, "_slicer_geom", {}) or {}
        # _slicer_geom keys are bare indices ("0", "1", ...) -- the "slicer:"
        # prefix is added only at persist time (_persist_geometry namespaces
        # them before writing to the bridge blob). Use bare keys here so the
        # lookup matches what _current_geometry stored.
        a_key = str(i)
        b_key = str(j)
        if a_key not in geom or b_key not in geom:
            # Not placed yet. auto_place arranges them on this very render, so
            # there is nothing to trade and nothing that could fail.
            self._persist_geometry(chart_map, kpi_map, cols, regen=False)
            return
        geom[a_key], geom[b_key] = geom[b_key], geom[a_key]
        self._slicer_geom = geom
        self._persist_geometry(chart_map, kpi_map, cols, regen=False)

    # -- Slots ---------------------------------------------------------------

    # -- Slicers: applying the selection ---------------------------------

    def _chart_recipe(self, uid: str) -> dict:
        """The saved recipe for one chart, or ``{}`` when there is none.

        ``run_chart_recipe`` needs ``chart_type``, and the analysis page keeps
        that in its own per-chart bridge key rather than inside meta -- so the
        two are joined here once, rather than at every call site that wants to
        rebuild a figure.
        """
        meta = self.bridge.get_chart_meta(uid)
        if (not isinstance(meta, dict)
                or (not meta.get("config") and not meta.get("engine"))):
            return {}
        recipe = dict(meta)
        # Injected, NOT read from meta: analysis_page stores meta as
        # {config, layout, typography} with no uid in it, and _rebuild_one
        # refuses a recipe without one (it is what keeps the rebuilt figure
        # attached to the card's geometry and notes). Without this line every
        # rebuild returned None and every affected chart silently kept its
        # stale, unfiltered figure -- a slicer that appears to do nothing.
        recipe["uid"] = uid
        recipe.setdefault("chart_type", self.bridge.get(f"chart_type_{uid}", ""))
        return recipe

    @staticmethod
    def _empty_fig():
        """An honest empty state for a filter that removes every row.

        Keeping the previous figure instead would show a chart of data that is
        no longer under the selection -- the most misleading thing a slicer
        could do, and a silent one.
        """
        from modules.chart_model import make_chart_model
        return make_chart_model(
            uid="empty-filter-result", chart_type="categorical",
            title="No data for this selection",
            data={"dimensions": [], "series": []},
            display={"empty_message": "No data for this selection",
                     "chart_background": "transparent",
                     "legend": {"show": False}},
            source={"engine": "polars"})

    def _apply_slicers(self, charts: list, slicers: list) -> list:
        """Re-run the charts the slicers affect, each against its own rows.

        Returns the list unchanged when nothing is active, which is the common
        case: a freshly added slicer has nothing ticked, and treating that as
        "match no rows" would blank the board the moment it is created.

        ``affected_charts`` decides WHICH charts to rebuild. A report-scoped
        slicer is universal -- every chart re-runs against the filtered rows
        (the model-filter model-filter behaviour), even charts that never plot the
        slicer's column. A chart-scoped slicer rebuilds only its target.

        Each chart is filtered against only the slicers that constrain it
        (:func:`slicers_for_chart`), so a chart-scoped slicer never leaks into
        an untargeted chart now that report slicers touch the whole board.
        ``filter_frames_by_chart`` computes each distinct filter set once, so a
        report-only board filters the data a single time regardless of chart
        count.
        """
        from services.chart_service import run_chart_recipe
        from services.slicer_service import (
            active_slicers, affected_charts, filter_frames_by_chart,
        )

        if not charts or not active_slicers(slicers):
            return list(charts)
        df = self.bridge.df
        if _df_is_empty(df):
            return list(charts)

        recipes = {c[0]: r for c in charts
                   for r in (self._chart_recipe(c[0]),) if r}
        hit = set(affected_charts(recipes, slicers))
        if not hit:
            return list(charts)

        try:
            data_model = getattr(self.bridge, "data_model", None)
            target_uids = [c[0] for c in charts if c[0] in hit]
            if data_model is not None and getattr(data_model, "tables", None):
                meta_map = {c[0]: self.bridge.get_chart_meta(c[0]) for c in charts if c}
                frames = data_model.filter_frames_for_charts(meta_map, slicers, target_uids)
            else:
                frames = filter_frames_by_chart(df, slicers, target_uids)
        except Exception:
            log.warning("_apply_slicers: filter failed; charts left unfiltered",
                        exc_info=True)
            return list(charts)

        out = []
        for chart in charts:
            uid = chart[0]
            if uid not in hit:
                out.append(chart)
                continue
            filtered = frames.get(uid, df)
            rebuilt = run_chart_recipe(recipes[uid], filtered)
            if rebuilt:
                # The STORED title is kept: ``rebuilt`` carries the runner's own
                # default, so taking it would silently discard a title the user
                # set in Layout.
                out.append((uid, chart[1], rebuilt[2], *chart[3:]))
            elif _df_is_empty(filtered):
                empty = self._empty_fig()
                empty["uid"] = uid
                out.append((uid, chart[1], empty, *chart[3:]))
            else:
                # None means either "no rows" or "recipe could not be rebuilt".
                # Only the first is a fact about the data. Reporting a fault as
                # "no data" would send the user hunting for a filter that is
                # not the problem, so the previous figure stays and the fault
                # goes to the log.
                log.warning("_apply_slicers: %r could not be rebuilt under the "
                            "filter; keeping the previous figure", uid)
                out.append(chart)
        return out

    @staticmethod
    def _slicer_values(slicers: list, df, data_model=None) -> dict:
        """Candidate values per list/dropdown slicer: ``{index: [values]}``.

        Prefers ``data_model.distinct_values_for_slicer`` when a RelationshipModel
        is active so model-level Sort-by-Column ordering (e.g. Month by MonthNum)
        is preserved automatically.
        """
        from services.filter_service import distinct_values

        out: dict = {}
        if _df_is_empty(df) and data_model is None:
            return out
        for i, s in enumerate(slicers or []):
            if not isinstance(s, dict):
                continue
            if str(s.get("widget") or "").lower() not in ("list", "dropdown"):
                continue
            try:
                vals = None
                if data_model is not None and hasattr(data_model, "distinct_values_for_slicer"):
                    vals = data_model.distinct_values_for_slicer(s, limit=500)
                if vals:
                    out[str(i)] = vals
                elif not _df_is_empty(df):
                    out[str(i)] = distinct_values(df, str(s.get("column") or ""))
            except Exception:
                log.debug("_slicer_values: index %d failed", i, exc_info=True)
        return out

    def _export_inputs(self) -> dict:
        """Everything both export formats need, read once.

        The saved file and the live canvas are the same report, so they read the
        same style dict and the same arrangement. That is why a session can be
        exported and then edited on: there is nothing in between to differ.
        """
        import polars as pl
        charts = self._active_page_charts()
        kpis = self.bridge.get("kpis", [])
        slicers = list(self.bridge.get("slicers", []) or [])
        cols = int(self.bridge.get("grid_cols_n", 2))
        # Geometry is computed from the UNFILTERED list: filtering replaces
        # figures, never uids, but reading it before the swap keeps the two
        # questions separate -- where cards are, and what they draw.
        tile_geom, kpi_geom = self._current_geometry(charts, kpis, cols)
        meta_map = {uid: self.bridge.get_chart_meta(uid) for uid, _, _ in charts}
        notes = {uid: self.bridge.get_note(uid) for uid, _, _ in charts}
        # The board and the saved file are rebuilt from the SAME filtered
        # charts, which is the whole reason the preview and the export cannot
        # disagree about what a slicer selected.
        charts = self._apply_slicers(charts, slicers)
        # KEPT BARE, exactly like kpi_geometry: generate_html_report reads
        # slicer_geometry by index ("0", "1" ...) and namespaces the entries
        # itself as it merges them into the board's own map. Passing
        # "slicer:0" here made both lookups miss, so every stored placement was
        # discarded and the card fell back to auto-place -- a drag that appears
        # to work and then springs back on the next render.
        slicer_geom = dict(getattr(self, "_slicer_geom", {}) or {})
        # Supply real slider bounds to both the editable canvas and the saved
        # HTML. The filter spec remains the same; these fields describe only
        # the control range and are ignored by the filtering algebra.
        slicers = self._enriched_slicer_defs(slicers)
        # FULL column-pruned dataset for the in-browser engine of the SAVED
        # file (no row cap). Built here because this is the only layer that
        # has the DataFrame -- build_export_report itself is headless.
        # Always built when a frame exists so the file filters + recomputes
        # KPIs offline. Failures degrade to a static export, never an error.
        report_payload = None
        if self.bridge.df is not None:
            try:
                from modules.report_data import build_report_payload
                # _chart_recipe (not meta_map): payload_columns needs recipes
                # carrying chart_type + config. Raw meta is {config, layout,
                # typography} with no chart_type, so chart_spec() on it yields
                # no filter columns and the file would embed slicer/KPI columns
                # only -- charts unfiltrable offline.
                report_payload = build_report_payload(
                    self.bridge.df,
                    {uid: self._chart_recipe(uid) for uid, _, _ in charts},
                    slicers, kpis)
            except Exception:
                log.debug('report payload not built; static export', exc_info=True)
                report_payload = None
        export_charts = build_export_charts(
            charts, meta_map=meta_map, notes=notes,
            chart_themes=self.bridge.get("ex_chart_themes", {}) or {},
        )
        return {
            "charts": charts,
            "export_charts": export_charts,
            "session_name": (self.session_name.text().strip()
                             or "Lytrize Report"),
            "orientation": ("landscape"
                            if self.layout_mode.currentText() == "Landscape"
                            else "portrait"),
            "state": self._export_style_dict(),
            "kpis": kpis,
            "dashboard_title": self.dash_title.text(),
            "show_title": self._active_page_show_title(),
            "grid_cols_n": cols,
            "tile_geometry": tile_geom,
            "kpi_geometry": kpi_geom,
            "slicers": slicers,
            "story_cards": list(self.bridge.get("story_cards", []) or []),
            "slicer_geometry": slicer_geom,
            "slicer_values": self._slicer_values(slicers, self.bridge.df, data_model=getattr(self.bridge, "data_model", None)),
            # Specs stay None on purpose: generate_html_report derives them
            # from the 6-tuple chart meta itself, so there is one derivation
            # path rather than two that could disagree.
            "report_payload": report_payload,
            # The canvas edits in free-form units, so preview and export both
            # render the free canvas. There is no grid left to fall back to: a
            # session saved before the free canvas is CONVERTED on load by
            # _current_geometry, not rendered through the old cell layout.
            "geometry_mode": "free",
        }

    def _on_export(self) -> None:
        """Export the dashboard as a standalone HTML file."""
        charts = self.bridge.get("charts", [])
        if not charts:
            QMessageBox.warning(self, "No Charts", "No charts to export.")
            return          # was missing: the export ran anyway, after warning

        # Same two-stage pipeline as the preview: input assembly (recipe
        # re-runs, payload JSON) runs off the UI thread, then the HTML
        # build. _start_export is unchanged -- it just receives its dict
        # from the worker instead of a synchronous call.
        self._export_format = "html"
        self._assemble_export_inputs("html")

    def _assemble_export_inputs(self, fmt: str) -> None:
        """Snapshot cheap state, then assemble heavy inputs off-thread."""
        for btn in (self.btn_export, self.btn_export_png, self.btn_export_pdf):
            btn.setEnabled(False)
        self.btn_export.setText("Working…")
        self.btn_export_png.setText("Rendering…")
        self.btn_export_pdf.setText("Printing…")
        snap = self._snapshot_inputs()
        # Self-contained HTML exports always include embedded pruned payload data
        # (including per-grain flattened tables for Relationship Models); PNG
        # exports stay on fast static/pushdown rendering.
        snap["is_html_export"] = (fmt == "html")
        if fmt == "html":
            snap["pushdown_mode"] = False
        # 1c: advance ONLY the export counter. The snapshot's token is the
        # preview's; reusing it here is what let a debounced preview regen
        # cancel an in-flight export.
        self._export_token += 1
        snap["token"] = self._export_token
        self._pending_export_snap = snap
        self._pending_export_fmt = fmt
        from desktop.workers import ReportInputsWorker
        worker = ReportInputsWorker(snap["token"], snap, parent=self)
        worker.ready.connect(self._on_export_inputs_ready)
        worker.failed.connect(
            lambda _t, err: self._on_export_failed(err))
        worker.finished.connect(worker.deleteLater)
        self._export_inputs_worker = worker
        worker.start()

    def _on_export_inputs_ready(self, token: int, partial: dict) -> None:
        """Stage 1 done: merge and hand the full dict to _start_export."""
        # 1c: the EXPORT token, not the shared preview token.
        if token != self._export_token:
            self._reset_export_buttons()
            return
        snap = getattr(self, "_pending_export_snap", None) or {}
        fmt = getattr(self, "_pending_export_fmt", "html")
        d = dict(snap)
        d.update(partial)
        if d.get("pages") is None:
            try:
                d["pages"] = self._pages_payload(d.get("raw_charts") or d.get("charts"),
                                                 self._page_state())
            except Exception:
                log.exception("page payload build failed; single-page export")
                d["pages"] = None
        # Buttons were already disabled by _assemble_export_inputs;
        # _start_export disables again (idempotent) and launches the build.
        self._start_export(d, fmt=fmt)

    def _start_export(self, d: dict, fmt: str) -> None:
        """Kick off an export for *fmt* ("html" or "png").

        One path for both formats: they build the identical document and differ
        only in what happens once the HTML comes back. That is deliberate -- it
        is what stops "the PNG looks different from the HTML" from ever being a
        bug, because there is only one document.
        """
        for btn in (self.btn_export, self.btn_export_png, self.btn_export_pdf):
            btn.setEnabled(False)
        self.btn_export.setText("Working…")
        self.btn_export_png.setText("Rendering…")
        self.btn_export_pdf.setText("Printing…")
        self._export_format = fmt
        # Task 1: stash the payload summary for the save dialog's
        # data-inclusion note (the finish handler only gets html + name).
        try:
            _pay = d.get("report_payload") or {}
            self._export_payload_rows = int(_pay.get("total_rows") or 0)
            self._export_payload_cols = len(_pay.get("columns") or [])
            from modules.report_data import payload_json_size
            self._export_payload_mb = payload_json_size(_pay) / (1024 * 1024)
        except Exception:
            self._export_payload_rows = 0
            self._export_payload_cols = 0
            self._export_payload_mb = 0.0
        self._export_worker = ExportWorker(
            d["export_charts"], d["session_name"], d["state"],
            orientation=d["orientation"],
            kpis=d["kpis"],
            dashboard_title=d["dashboard_title"],
            grid_cols_n=d["grid_cols_n"],
            tile_geometry=d["tile_geometry"],
            kpi_geometry=d["kpi_geometry"],
            slicers=d["slicers"],
            slicer_geometry=d["slicer_geometry"],
            slicer_values=d["slicer_values"],
            report_payload=d.get("report_payload"),
            geometry_mode=d["geometry_mode"],
            pages=d.get("pages"),
            # 1b: ExportWorker has always accepted timestamp and _start_export
            # never passed it, so the timestamp card was dropped from saved
            # HTML/PNG too -- not only from the canvas.
            timestamp=d.get("timestamp"),
            story_cards=d.get("story_cards"),
            show_title=bool(d.get("show_title", True)),
            parent=self,
        )
        self._export_worker.finished_ok.connect(self._on_export_finished)
        self._export_worker.failed.connect(self._on_export_failed)
        self._export_worker.finished.connect(self._export_worker.deleteLater)
        self._export_worker.start()

    def _on_export_png(self) -> None:
        """Export the dashboard as a full-page PNG.

        Deliberately NOT a screenshot of the live Qt panel. That would have to
        composite native widgets together with embedded QWebEngineView charts in
        one grab, which has a well-documented history of not reliably capturing
        GPU-accelerated WebEngine content on some platforms. Rendering the
        already-correct report in a dedicated, single-purpose offscreen webview
        sidesteps that entirely.
        """
        if not self.bridge.get("charts", []):
            QMessageBox.warning(self, "No Charts", "No charts to export.")
            return          # was missing: the export ran anyway, after warning

        self._export_format = "png"
        self._assemble_export_inputs("png")

    def _on_export_pdf(self) -> None:
        """Export all dashboard pages as a print-ready multi-page PDF."""
        if not self.bridge.get("charts", []):
            QMessageBox.warning(self, "No Charts", "No charts to export.")
            return

        self._export_format = "pdf"
        self._assemble_export_inputs("pdf")

    def _report_image_warnings(self) -> None:
        """Tell the user, NON-BLOCKINGLY, which decorative images were dropped.

        An image that cannot be embedded used to ABORT the whole export. It is
        now skipped and recorded instead, but skipping it silently would be
        its own bug: the user would open the file and wonder why the background
        is missing. The status bar is used rather than a modal because the drop
        is not an error the user has to act on, and a dialog here would land in
        the middle of the save flow.
        """
        try:
            from modules.echarts_export import take_image_warnings
        except Exception:
            return
        try:
            warnings = take_image_warnings() or []
        except Exception:
            return
        if not warnings:
            return
        text = warnings[0] if len(warnings) == 1 else (
            f"{warnings[0]} (+{len(warnings) - 1} more)")
        log.warning("export dropped images: %s", "; ".join(warnings))
        try:
            QToolTip.showText(QCursor.pos(),
                              "Export continued without "
                              + ("an image" if len(warnings) == 1 else
                                 f"{len(warnings)} images")
                              + ".\n" + "\n".join(warnings), self)
        except Exception:
            log.debug("image warning tooltip failed", exc_info=True)
        try:
            self.status_message.emit(f"Export continued without: {text}")
        except Exception:
            log.debug("image warning status message failed", exc_info=True)

    def _on_export_finished(self, html: str, safe_file: str) -> None:
        """Handle a finished build.

        For PNG this only hands off to the renderer and RETURNS. It used to fall
        through, so "Export PNG" also popped a second dialog offering to save an
        .html file the user never asked for.
        """
        _fmt = getattr(self, "_export_format", "html")
        if _fmt == "png":
            self._render_html_to_png(html, safe_file)
            return
        if _fmt == "pdf":
            self._render_html_to_pdf(html, safe_file)
            return

        self._reset_export_buttons()
        self._report_image_warnings()
        # Task 1: data-inclusion summary. The file embeds the FULL pruned
        # dataset (user decision 2026-10-19, no row cap), so say how much
        # data travels with it before the user picks a location.
        n_rows = int(getattr(self, "_export_payload_rows", 0) or 0)
        n_cols = int(getattr(self, "_export_payload_cols", 0) or 0)
        if n_rows and n_cols:
            try:
                mb = float(getattr(self, "_export_payload_mb", 0.0) or 0.0)
                size_note = (f"\n\nThis interactive copy embeds ~{mb:.1f} MB "
                             f"({n_rows:,} rows × {n_cols} columns).")
            except Exception:
                size_note = (f"\n\nThis interactive copy embeds {n_rows:,} rows "
                             f"× {n_cols} columns.")
        elif n_rows or n_cols:
            size_note = "\n\nThis copy embeds session data for offline filtering."
        else:
            size_note = ("\n\nStatic copy: no dataset embedded (slicers show "
                         "snapshots only).")
        advisories = self._html_export_advisories(n_rows)
        if advisories:
            size_note += "\n\n" + "\n".join(advisories)
        file_path, _ = QFileDialog.getSaveFileName(
            self, "Save Dashboard" + size_note,
            str(Path.home() / f"{safe_file}.html"),
            "HTML Files (*.html)",
        )
        if not file_path:
            return
        try:
            Path(file_path).write_text(html, encoding="utf-8")
            try:
                self.bridge.record_report_built(
                    self.session_name.text().strip() or self.dash_title.text().strip() or safe_file,
                    "html")
            except Exception:
                log.debug("report-built bookkeeping failed", exc_info=True)
            QMessageBox.information(self, "Export Complete",
                                    f"Dashboard saved to:\n{file_path}")
        except Exception as exc:
            log.error("Export write failed: %s", exc)
            QMessageBox.critical(self, "Export Error", str(exc))

    def _reset_export_buttons(self) -> None:
        """Put both export buttons back the way they started."""
        self.btn_export.setEnabled(True)
        self.btn_export.setText("Export HTML")
        self.btn_export_png.setEnabled(True)
        self.btn_export_png.setText("Export PNG")
        self.btn_export_pdf.setEnabled(True)
        self.btn_export_pdf.setText("Export PDF")

    def _html_export_advisories(self, n_rows: int) -> list[str]:
        """Return non-blocking advisories for large datasets or USERELATIONSHIP() metrics."""
        notes: list[str] = []
        if int(n_rows or 0) > 250_000:
            notes.append(
                "Large dataset advisory: embedding >250,000 rows in standalone HTML "
                "may take a few seconds to open in a web browser."
            )
        try:
            cat = getattr(self.bridge, "semantic_catalog", None)
            metrics = list(cat.list_metrics()) if cat is not None and hasattr(cat, "list_metrics") else []
            if any("USERELATIONSHIP(" in str(getattr(m, "formula", "") or "").upper() for m in metrics):
                notes.append(
                    "Note: Semantic metrics using USERELATIONSHIP() display their "
                    "pre-computed snapshot values in standalone HTML."
                )
        except Exception:
            pass
        return notes

    def _render_html_to_png(self, html: str, safe_file: str) -> None:
        """Render every dashboard page (1..N) to a tight single-page PNG offscreen."""
        try:
            from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
        except ImportError:
            self._reset_export_buttons()
            QMessageBox.critical(
                self,
                "PNG Export Unavailable",
                "QtWebEngine is not available in this build, "
                "so PNG rendering can't run. HTML export still works.",
            )
            return

        from desktop.widgets.report_exporter import OffscreenPngExporter

        width_map = {"Auto": 1200, "Narrow": 1000, "Wide": 1500, "Full": 1200}
        render_width = width_map.get(self._current_style_dict().get("ex_width", "Auto"), 1200)

        prev = getattr(self, "_png_exporter", None)
        if prev is not None:
            prev.cleanup()
        self._png_exporter = OffscreenPngExporter(
            on_done=self._finish_png_export,
            render_width=render_width,
        )
        self._png_exporter.start(html, safe_file)
    # One-shot JS predicate run against the offscreen export page. Returns
    # "wait" until ECharts has initialized and sized every chart before PNG
    # capture. The data and map boundaries are local and do not need tiles.
    _PNG_SETTLE_JS = (
        "(function(){try{"
        "if(!window.echarts){return 'wait';}"
        "var rs=document.querySelectorAll('.ly-page.on .chart');if(!rs.length){rs=document.querySelectorAll('.chart');}var maps=0;"
        "for(var i=0;i<rs.length;i++){"
        "if(!rs[i].clientWidth||!rs[i].clientHeight){return 'wait';}"
        "var isMap=!!(rs[i].querySelector('canvas.maplibregl-canvas,canvas.lytrize-map-3d'));"
        "if(isMap){maps++;continue;}"
        "var c=echarts.getInstanceByDom(rs[i]);"
        "if(!c){return 'wait';}"
        "c.resize();}"
        "return 'ok:'+maps;"
        "}catch(e){return 'ok:0';}})()"
    )

    # Space between settle polls, and the consecutive-"ok" polls required
    # before the grab when no map is on the page. Each poll is one interval
    # apart, so this is also the settle grace after the charts report ready.
    _PNG_SETTLE_INTERVAL_MS = 250
    _PNG_SETTLE_OK_BASE = 2

    @classmethod
    def _png_settle_required_oks(cls, map_count: int) -> int:
        """Consecutive ready polls needed before capturing.

        Charts need a couple of quiet frames; a map needs longer still for
        its vector labels / raster tiles to blit after the style reports
        loaded, so each map canvas buys two extra polls.
        """
        return cls._PNG_SETTLE_OK_BASE + 2 * max(0, int(map_count))

    def _poll_png_settle(self, safe_file: str) -> None:
        """Probe the offscreen page and schedule the capture when it holds."""
        view = getattr(self, "_png_render_view", None)
        if view is None:
            return            # export cancelled/nulled underneath us
        try:
            view.page().runJavaScript(
                self._PNG_SETTLE_JS,
                lambda result: self._on_png_settle(safe_file, result))
        except Exception:
            log.debug("PNG settle probe failed; capturing on the old fixed "
                      "delay", exc_info=True)
            QTimer.singleShot(1200, lambda: self._capture_png(safe_file))

    def _on_png_settle(self, safe_file: str, result) -> None:
        """React to one settle probe; capture, retry, or time out."""
        if getattr(self, "_png_render_view", None) is None:
            return
        text = str(result if result is not None else "ok:0")
        ready = text.startswith("ok")
        try:
            map_count = int(text.split(":", 1)[1])
        except (IndexError, ValueError):
            map_count = 0
        expired = time.monotonic() >= float(
            getattr(self, "_png_settle_deadline", 0.0))
        if ready:
            self._png_settle_oks = int(getattr(self, "_png_settle_oks", 0)) + 1
            if self._png_settle_oks >= self._png_settle_required_oks(map_count):
                self._capture_png(safe_file)
                return
        elif not expired:
            self._png_settle_oks = 0
        if expired:
            # Capture whatever is on screen rather than hanging the export
            # forever: a chart that never finishes rendering should still
            # produce a picture.
            self._capture_png(safe_file)
            return
        QTimer.singleShot(self._PNG_SETTLE_INTERVAL_MS,
                          lambda: self._poll_png_settle(safe_file))

    def _capture_png(self, safe_file: str) -> None:
        """Grab the fully-rendered offscreen view and hand off to save."""
        pixmap = self._png_render_view.grab()
        self._finish_png_export(pixmap, safe_file)

    def _cleanup_png_render(self) -> None:
        """Perform cleanup png render."""
        view = getattr(self, "_png_render_view", None)
        self._png_render_view = None
        if view is not None:
            try:
                view.close()
                view.deleteLater()
            except Exception:
                pass
        html_path = getattr(self, "_png_render_html_path", None)
        self._png_render_html_path = None
        if html_path is not None:
            try:
                Path(html_path).unlink(missing_ok=True)
            except Exception:
                pass

    def _finish_png_export(self, captures, safe_file: str) -> None:
        """Save one PNG for single-page dashboards or one PNG per page for multi-page dashboards."""
        self._reset_export_buttons()
        self._report_image_warnings()
        self._png_exporter = None

        # Normalize either a single QPixmap (legacy callers) or list[(page_name, QPixmap)]
        if isinstance(captures, list):
            valid = [
                (str(name or f"page{idx + 1}"), pm)
                for idx, (name, pm) in enumerate(captures)
                if pm is not None and not pm.isNull()
            ]
        elif captures is not None and not captures.isNull():
            valid = [("page1", captures)]
        else:
            valid = []

        if not valid:
            QMessageBox.critical(
                self,
                "PNG Export Failed",
                "Could not render the dashboard to an image.",
            )
            self._cleanup_png_render()
            return

        dialog_title = (
            "Save Dashboard as Image"
            if len(valid) == 1
            else f"Save {len(valid)} Dashboard Pages as PNG (Base Filename)"
        )
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            dialog_title,
            str(Path.home() / f"{safe_file}.png"),
            "PNG Files (*.png)",
        )
        if file_path:
            base = Path(file_path)
            saved_paths: list[str] = []
            if len(valid) == 1:
                if valid[0][1].save(str(base), "PNG"):
                    saved_paths.append(str(base))
            else:
                import re
                stem = base.stem or safe_file
                parent = base.parent
                for idx, (page_name, pm) in enumerate(valid, start=1):
                    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", page_name).strip("_")[:32] or f"p{idx}"
                    out_path = parent / f"{stem}_page{idx}_{slug}.png"
                    if pm.save(str(out_path), "PNG"):
                        saved_paths.append(str(out_path))

            if saved_paths:
                try:
                    self.bridge.record_report_built(
                        self.session_name.text().strip() or self.dash_title.text().strip() or safe_file,
                        "png",
                    )
                except Exception:
                    log.debug("report-built bookkeeping failed", exc_info=True)
                if len(saved_paths) == 1:
                    QMessageBox.information(
                        self,
                        "Export Complete",
                        f"Dashboard image saved to:\n{saved_paths[0]}",
                    )
                else:
                    listing = "\n".join(saved_paths)
                    QMessageBox.information(
                        self,
                        "Export Complete",
                        f"Saved {len(saved_paths)} dashboard page images:\n{listing}",
                    )
            else:
                QMessageBox.critical(self, "Export Error", "Failed to save the PNG file(s).")

        self._cleanup_png_render()

    def _render_html_to_pdf(self, html: str, safe_file: str) -> None:
        """Render the exported HTML report to a multi-page PDF offscreen."""
        try:
            from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
        except ImportError:
            self._reset_export_buttons()
            QMessageBox.critical(
                self,
                "PDF Export Unavailable",
                "QtWebEngine is not available in this build, "
                "so PDF rendering can't run. HTML export still works.",
            )
            return

        from desktop.widgets.report_exporter import OffscreenPdfExporter

        width_map = {"Auto": 1200, "Narrow": 1000, "Wide": 1500, "Full": 1200}
        style_dict = self._current_style_dict()
        render_width = width_map.get(style_dict.get("ex_width", "Auto"), 1200)
        orientation = self.orientation_combo.currentText() if hasattr(self, "orientation_combo") else "Landscape"

        prev = getattr(self, "_pdf_exporter", None)
        if prev is not None:
            prev.cleanup()
        self._pdf_exporter = OffscreenPdfExporter(
            on_done=self._finish_pdf_export,
            orientation=orientation,
            render_width=render_width,
        )
        self._pdf_exporter.start(html, safe_file)

    def _finish_pdf_export(self, pdf_bytes, safe_file: str) -> None:
        """Prompt for save location and write the rendered PDF bytes."""
        self._reset_export_buttons()
        self._report_image_warnings()
        self._pdf_exporter = None

        if not pdf_bytes:
            QMessageBox.critical(
                self,
                "PDF Export Failed",
                "Could not render the dashboard to a PDF document.",
            )
            return

        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Dashboard as PDF",
            str(Path.home() / f"{safe_file}.pdf"),
            "PDF Files (*.pdf)",
        )
        if not file_path:
            return
        try:
            Path(file_path).write_bytes(pdf_bytes)
            try:
                self.bridge.record_report_built(
                    self.session_name.text().strip() or self.dash_title.text().strip() or safe_file,
                    "pdf",
                )
            except Exception:
                log.debug("report-built bookkeeping failed", exc_info=True)
            QMessageBox.information(
                self,
                "Export Complete",
                f"Dashboard PDF saved to:\n{file_path}",
            )
        except Exception as exc:
            log.error("PDF export write failed: %s", exc)
            QMessageBox.critical(self, "Export Error", str(exc))

    def _on_export_failed(self, error: str) -> None:
        """Handle export failure from the worker."""
        self.btn_export.setEnabled(True)
        self.btn_export.setText("Export HTML")
        self.btn_export_png.setEnabled(True)
        self.btn_export_png.setText("Export PNG")
        self.btn_export_pdf.setEnabled(True)
        self.btn_export_pdf.setText("Export PDF")
        log.error("Export failed: %s", error)
        QMessageBox.critical(self, "Export Error", error)

    def _on_save(self) -> None:
        """Save the current dashboard as a session."""
        charts = self.bridge.get("charts", [])
        if not charts:
            QMessageBox.warning(self, "No Charts", "No charts to save.")
            return

        user_id = self.bridge.get("user_id")
        if not user_id:
            QMessageBox.warning(self, "No User", "No user session found.")
            return

        session_name = self.session_name.text().strip() or "Lytrize Session"
        dash_title = self.dash_title.text()
        layout_mode = "landscape" if self.layout_mode.currentText() == "Landscape" else "portrait"

        # Check if we're editing an existing session
        editing_sid = self.bridge.get("editing_session_id")
        if editing_sid:
            reply = QMessageBox.question(
                self, "Overwrite Session?",
                f"Session '{session_name}' already exists.\nDo you want to overwrite it?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            )
            if reply == QMessageBox.Cancel:
                return
            if reply == QMessageBox.No:
                # Prompt for new name
                new_name, ok = QInputDialog.getText(
                    self, "Save As", "Enter a new session name:",
                    text=f"{session_name} (copy)"
                )
                if not ok or not new_name.strip():
                    return
                session_name = new_name.strip()
                editing_sid = None  # Create new session

        # Build charts JSON
        from services.chart_service import charts_to_json
        meta_map = {
            uid: self.bridge.get_chart_meta(uid)
            for uid, _, _ in charts
        }
        notes = {
            uid: self.bridge.get_note(uid)
            for uid, _, _ in charts
        }
        type_map = {
            uid: (
                self.bridge.get(f"chart_type_{uid}", "")
                or (fig.get("chart_type") if isinstance(fig, dict) else "")
                or ""
            )
            for uid, _, fig in charts
        }
        charts_json = charts_to_json(
            charts, notes=notes, meta_map=meta_map, type_map=type_map
        )

        df = self.bridge.df
        grid_cols_n = int(self.bridge.get("grid_cols_n", 2))
        # The tiling canvas is the live arrangement, so save what IT holds --
        # reading grid_fullwidth here would persist the old boolean map and
        # throw away everything the user dragged or resized.
        # One blob for the whole arrangement: chart tiles keyed by uid, KPI
        # tiles keyed by their index string. Same column, so a session saved
        # before KPIs were tiles still round-trips untouched.
        active_charts = self._active_page_charts()
        chart_geom, kpi_geom = self._current_geometry(
            active_charts, self.bridge.get("kpis", []), grid_cols_n)
        # Persist the entire free-canvas arrangement, including slicers and
        # the mode marker. Omitting the marker caused fractional x/w values to
        # be interpreted as legacy integer grid cells on restore; omitting the
        # slicer map made slicers jump back to their default positions.
        slicer_geom = dict(getattr(self, "_slicer_geom", {}) or {})
        grid_fullwidth_json = json.dumps({
            **chart_geom, **kpi_geom,
            **{f"slicer:{key}": value for key, value in slicer_geom.items()},
            _MODE_KEY: _FREE_MODE,
        }, allow_nan=False)
        # The 23-key style dict (colors, typography, layout density from
        # the dashboard style panel) was being read/applied correctly
        # during a live session but never persisted at all -- the DB
        # already has export_text_json/export_colours_json columns for
        # this (confirmed against the old codebase), but nothing here
        # ever wrote to them. Storing the whole style dict as one blob
        # in export_colours_json rather than replicating the old
        # codebase's exact text/colours key split -- this is a fresh,
        # internal-only column for this app, not required to match the
        # old JSON shape for any compatibility reason, and one dict
        # matching _current_style_dict()/_STYLE_DEFAULTS exactly is
        # simpler to keep correct than a hand-maintained translation
        # layer between two different key-naming conventions.
        # Raw stored values, NOT the live theme-following dict: persisting the
        # resolved light-mode colours would turn them into what looks like a
        # deliberate user override on the next load, so the dashboard would
        # stick to light colours after switching back to dark.
        export_colours_json = json.dumps(self._export_style_dict())
        # The whole-package bundle: persist the DataFrame + slicer definitions
        # alongside the charts, so a session reopened after the app is closed
        # has its data back and its slicers work -- the reported "session gets
        # cleaned / can't filter after reopen" bug. Best-effort: a failure here
        # still saves the session (the pre-bundle behaviour), never the reverse.
        from services.session_bundle import save_dataset
        dataset_hash, dataset_uri = save_dataset(df)
        if dataset_hash:
            self.bridge.set("dataset_hash", dataset_hash)
        slicers_json = json.dumps(list(self.bridge.get("slicers", []) or []))
        try:
            from services import page_state
            pages_json = page_state.page_state_json(
                page_state.assemble_from_bridge(self.bridge.get))
        except Exception as exc:
            log.warning("page state assembly failed; saving default pages: %s", exc)
            pages_json = "{}"
        try:
            from services.session_refresh_service import (
                infer_format_from_name,
                redact_source_spec,
            )
            _raw_spec = self.bridge.get("source_spec")
            if not isinstance(_raw_spec, dict) or not _raw_spec:
                _fn = str(self.bridge.get("file_name", "") or "")
                _raw_spec = {
                    "kind": "file",
                    "format": infer_format_from_name(_fn),
                    "file_name": _fn,
                    "label": _fn,
                }
            _redacted_spec = redact_source_spec(_raw_spec, df=df)
            _sc = self.bridge.semantic_catalog
            if _sc is not None and hasattr(_sc, "to_dict"):
                try:
                    _sc_dict = _sc.to_dict()
                    if _sc_dict:
                        _redacted_spec["_semantic_catalog"] = _sc_dict
                except Exception:
                    pass
            source_spec_json = json.dumps(_redacted_spec)
        except Exception:
            source_spec_json = "{}"
        try:
            def _save_as_new_session() -> int | None:
                new_sid = save_session_db(
                    user_id=user_id,
                    session_name=session_name,
                    file_name=self.bridge.get("file_name", ""),
                    rows=df.shape[0] if df is not None else 0,
                    cols=df.shape[1] if df is not None else 0,
                    analysis_types=self.bridge.get("selected_analyses", []),
                    charts_json=charts_json,
                    dashboard_title=dash_title,
                    kpis_json=json.dumps(self.bridge.get("kpis", [])),
                    layout_mode=layout_mode,
                    grid_cols_n=grid_cols_n,
                    grid_fullwidth_json=grid_fullwidth_json,
                    export_colours_json=export_colours_json,
                    dataset_uri=dataset_uri,
                    dataset_hash=dataset_hash,
                    slicers_json=slicers_json,
                    pages_json=pages_json,
                    pipeline_json=self.bridge.pipeline.to_json(),
                    source_spec_json=source_spec_json,
                    model_json=self.bridge.model_json(),
                )
                if getattr(self, "_draft_save_timer", None) is not None:
                    self._draft_save_timer.stop()
                if new_sid:
                    self.bridge.set("editing_session_id", new_sid)
                    self.bridge.set("editing_session_name", session_name)
                if hasattr(self.bridge, "mark_saved"):
                    self.bridge.mark_saved(new_sid, clear_draft_row=True)
                else:
                    clear_draft(user_id)
                invalidate_sessions_cache()
                return new_sid

            if editing_sid:
                # Update existing session (pass keyword args; update_session_db
                # has a different parameter order than save_session_db).
                from services.database_service import update_session_db
                updated = update_session_db(
                    session_id=editing_sid,
                    session_name=session_name,
                    charts_json=charts_json,
                    analysis_types=self.bridge.get("selected_analyses", []),
                    user_id=user_id,
                    dashboard_title=dash_title,
                    kpis_json=json.dumps(self.bridge.get("kpis", [])),
                    layout_mode=layout_mode,
                    grid_cols_n=grid_cols_n,
                    grid_fullwidth_json=grid_fullwidth_json,
                    export_colours_json=export_colours_json,
                    dataset_uri=dataset_uri,
                    dataset_hash=dataset_hash,
                    slicers_json=slicers_json,
                    pages_json=pages_json,
                    pipeline_json=self.bridge.pipeline.to_json(),
                    file_name=self.bridge.get("file_name") or None,
                    rows=df.shape[0] if df is not None else None,
                    cols=df.shape[1] if df is not None else None,
                    source_spec_json=source_spec_json,
                    model_json=self.bridge.model_json(),
                )
                if updated:
                    if getattr(self, "_draft_save_timer", None) is not None:
                        self._draft_save_timer.stop()
                    self.bridge.set("editing_session_id", editing_sid)
                    self.bridge.set("editing_session_name", session_name)
                    if hasattr(self.bridge, "mark_saved"):
                        self.bridge.mark_saved(editing_sid, clear_draft_row=True)
                    else:
                        clear_draft(user_id)
                    invalidate_sessions_cache()
                    QMessageBox.information(self, "Updated",
                                            f"Session '{session_name}' updated successfully.")
                else:
                    # The target row no longer exists (for example, the session was
                    # deleted from Home while still loaded). Preserve the user's work
                    # by saving as a new session instead of reporting a false update.
                    log.warning(
                        "update_session_db returned False for session_id=%s; "
                        "saving as a new session to preserve work.",
                        editing_sid,
                    )
                    self.bridge.set("editing_session_id", None)
                    self.bridge.set("editing_session_name", "")
                    sid = _save_as_new_session()
                    if sid:
                        QMessageBox.information(
                            self,
                            "Saved As New Session",
                            f"The original saved session was no longer available, so "
                            f"'{session_name}' was saved as a new session.",
                        )
                    else:
                        QMessageBox.warning(
                            self,
                            "Save Issue",
                            "The original saved session was no longer available, and a "
                            "new session could not be created. Please try again.",
                        )
            else:
                # Create new session
                sid = _save_as_new_session()
                if sid:
                    QMessageBox.information(self, "Saved",
                                            f"Session '{session_name}' saved successfully.")
                else:
                    QMessageBox.warning(self, "Save Issue",
                                        "The session could not be saved. Please try again.")
        except Exception as exc:
            log.error("Save failed: %s", exc)
            QMessageBox.critical(self, "Save Error", str(exc))

    def _on_bridge_state_changed(self, key: str, value) -> None:
        """A state key changed somewhere other than this page.

        The per-chart slicer entry on the Analysis page writes
        ``bridge.set("slicers", ...)``; this board is a different page, so it
        listens for that key and patches/rebuilds only when an external change
        actually altered slicer state. Local filter selections already update
        the worker and must never trigger a report rebuild.
        """
        if getattr(self, "_switching_page", False):
            return
        if str(key) == "model_table_updated":
            self._last_inputs_payload = None
            self._rendered_uids = None
            self._rendered_fig_sigs = {}
            self._rendered_payload_cols = frozenset()
            if self.isVisible():
                self._schedule_regen()
            else:
                self._needs_refresh = True
            return
        if str(key) == "source_spec":
            self._update_cloud_sync_button()
            return
        if str(key) != "slicers":
            return
        signature = self._slicer_signature(value or [])
        if signature == self._slicer_state_signature:
            return
        self._slicer_state_signature = signature
        try:
            self._refresh_slicer_count()
            if not self._sync_slicers_live():
                self._schedule_regen()
        except Exception:
            log.debug("slicer state refresh failed", exc_info=True)

    def _on_charts_changed(self, charts) -> None:
        """Handle charts_changed signal."""
        if not self.isVisible():
            self._needs_refresh = True
            return
        self._refresh_charts()
        self._refresh_kpis()

    def showEvent(self, event) -> None:  # noqa: N802
        """Handle widget show initialization."""
        super().showEvent(event)
        if getattr(self, "_needs_refresh", False):
            self._needs_refresh = False
            self._refresh_charts()
            self._refresh_kpis()

    # -- Chart management ---------------------------------------------------

    def _refresh_charts(self) -> None:
        """Reconcile the board with the current chart list and rebuild it.

        There are no Qt chart widgets to create, update or tear down any more:
        the report renders the charts, so "refreshing" is just re-reading the
        list, re-placing any tile whose chart arrived or vanished, and asking
        for a rebuild. That removes the whole class of bug where rebuilding a
        card reloaded its QWebEngineView and flashed the entire board -- the
        "the app reopened itself" symptom.
        """
        all_charts = self.bridge.get("charts", []) or []
        page_charts = self._active_page_charts()
        cols = int(self.bridge.get("grid_cols_n", 2))
        self._refresh_chart_image_targets()

        # Drop geometry for charts that are gone from the active page.
        self._prune_geometry([c[0] for c in page_charts])

        # The board this regen is about to render: note which charts are NEW
        # relative to the committed document. A chart generated while the
        # board is on screen gets injected into the live DOM instead of
        # forcing a full document reload.
        rendered = getattr(self, "_rendered_uids", None)
        current_uids = [c[0] for c in page_charts if c and c[0]]
        if rendered is None:
            self._pending_added_uids = []
        else:
            added = [u for u in current_uids if u not in rendered]
            removed = [u for u in rendered if u not in set(current_uids)]
            self._pending_added_uids = added if added and not removed else []

        self.lbl_empty.setVisible(len(page_charts) == 0)
        if self._try_reconcile_charts_live():
            return
        self._schedule_regen(immediate=True)

    def _prune_geometry(self, chart_uids) -> None:
        """Forget stored placement for charts that no longer exist."""
        stored = dict(self.bridge.get("tile_geometry", {}) or {})
        # The free-canvas mode marker is preserved: it is not a chart or KPI
        # tile, but dropping it here would make the next _current_geometry treat
        # the board as a marker-less legacy blob and re-run the grid heuristic.
        # Slicer tiles are preserved too: "slicer:0" matches neither a chart
        # uid nor a KPI key, so the old filter deleted the slicer's placement
        # on EVERY prune -- and prune runs on every _refresh_charts. The next
        # render then auto-placed the slicer back at its default slot, which
        # membership is owned by the slicer handlers, not by this pruner.
        #
        # The title band is preserved for the SAME reason. It is not a chart
        # (its key is the reserved __title__), so the old filter dropped it on
        # every prune; the next _current_geometry then took ensure_title_band's
        # "first board" branch and shifted EVERY card down by one title band +
        # gap. That is the "a card I put at the top jumps back down every time I
        # open its settings and come back" report -- the board visibly sank a
        # row on each edit round-trip.
        story_uids = {
            str(c["uid"]) for c in (self.bridge.get("story_cards", []) or [])
            if isinstance(c, dict) and c.get("uid")
        }
        keep = {u: g for u, g in stored.items() if u in set(chart_uids)
                or u in story_uids or str(u).startswith("card_")
                or _is_kpi_key(u) or _is_slicer_key(u)
                or u == _MODE_KEY or u == _TITLE_UID or u == _TIMESTAMP_UID}
        if keep != stored:
            self.bridge.set("tile_geometry", keep)

    def _effective_title_text(self) -> str:
        """Read the live report title from the Qt inputs (never missing bridge keys)."""
        dt = getattr(self, "dash_title", None)
        sn = getattr(self, "session_name", None)
        raw = dt.text().strip() if dt is not None and hasattr(dt, "text") else ""
        if not raw and sn is not None and hasattr(sn, "text"):
            raw = sn.text().strip()
        return raw

    @staticmethod
    def _kpi_fit_spec(kpi_def: dict) -> dict:
        if not isinstance(kpi_def, dict):
            return {"label": "", "value_text": "", "has_sparkline": False}
        label = str(kpi_def.get("label") or kpi_def.get("name") or "").strip()
        val_raw = kpi_def.get("value")
        val_text = str(val_raw) if val_raw not in (None, "") else str(kpi_def.get("format_sample") or "000,000")
        sp = kpi_def.get("sparkline")
        has_spark = bool(sp.get("enabled", True)) if isinstance(sp, dict) else bool(sp)
        return {"label": label, "value_text": val_text, "has_sparkline": has_spark}

    @staticmethod
    def _slicer_fit_spec(slicer_def: dict) -> dict:
        if not isinstance(slicer_def, dict):
            return {"widget": "list", "label": "", "options": []}
        widget = str(slicer_def.get("widget") or "list").strip().lower()
        label = str(slicer_def.get("label") or slicer_def.get("column") or slicer_def.get("name") or "").strip()
        spec = slicer_def.get("spec") if isinstance(slicer_def.get("spec"), dict) else {}
        raw_opts = spec.get("options") or spec.get("values") or slicer_def.get("options") or slicer_def.get("values") or []
        opts = []
        for o in raw_opts:
            if isinstance(o, dict):
                opts.append(str(o.get("label") or o.get("value") or ""))
            else:
                opts.append(str(o))
        return {"widget": widget, "label": label, "options": opts}

    def _on_tidy_layout(self) -> None:
        """Re-flow ONLY the active viewing page into clean banded sections.

        Places the header (title + optional timestamp) at the top, followed by
        a neatly tiled KPI & Slicer strip across the upper band, then Charts and
        Story Cards packed below — preserving every card's size and leaving
        other pages' geometries completely untouched.
        """
        self._record_board_undo("Tidy layout")
        charts = self._active_page_charts()
        kpis = self.bridge.get("kpis", [])
        cols = int(self.bridge.get("grid_cols_n", 2))
        chart_map, kpi_map = self._current_geometry(charts, kpis, cols)
        story_uid_set = {
            str(c["uid"]) for c in (self.bridge.get("story_cards", []) or [])
            if isinstance(c, dict) and c.get("uid")
        }
        title_map = ({_TITLE_UID: chart_map[_TITLE_UID]}
                     if _TITLE_UID in chart_map else {})
        story_map = {u: g for u, g in chart_map.items() if str(u) in story_uid_set}
        pure_chart_map = {
            u: g for u, g in chart_map.items()
            if u != _TITLE_UID and u != _TIMESTAMP_UID and str(u) not in story_uid_set
        }
        slicer_defs = list(self.bridge.get("slicers", []) or [])
        slicer_ns = {
            f"slicer:{k}": v
            for k, v in (getattr(self, "_slicer_geom", {}) or {}).items()
            if str(k).isdigit() and int(str(k)) < len(slicer_defs)
        }
        gap = self._gap_px()
        stamp = (self._timestamp_tile() or {})
        stamp_map = ({_TIMESTAMP_UID: dict(stamp["geometry"])}
                     if stamp.get("geometry") else {})
        slicer_widgets = {
            f"slicer:{i}": str(sd.get("widget") or "")
            for i, sd in enumerate(slicer_defs)
            if isinstance(sd, dict)
        }
        slicer_specs = {
            f"slicer:{i}": self._slicer_fit_spec(sd)
            for i, sd in enumerate(slicer_defs)
            if isinstance(sd, dict)
        }
        kpi_specs = {
            f"kpi:{i}": self._kpi_fit_spec(kd)
            for i, kd in enumerate(kpis)
            if isinstance(kd, dict)
        }
        title_size = self.bridge.get("ex_title_size", _STYLE_DEFAULTS["ex_title_size"])
        raw_title_text = self._effective_title_text()
        fitted_title_h = tile_geometry.title_band_height(title_size, False)
        combined = tile_geometry.tidy_dashboard(
            title_map=title_map,
            kpi_map={f"kpi:{k}": v for k, v in kpi_map.items()},
            slicer_map=slicer_ns,
            chart_map=pure_chart_map,
            story_map=story_map,
            stamp_map=stamp_map,
            gap_px=gap,
            fit_sizes=True,
            title_h=fitted_title_h,
            title_text=raw_title_text,
            title_size=title_size,
            slicer_widgets=slicer_widgets,
            kpi_specs=kpi_specs,
            slicer_specs=slicer_specs,
        )
        self._slicer_geom = {
            u.split(":", 1)[1]: g
            for u, g in combined.items()
            if u in slicer_ns
        }
        self._persist_geometry(
            {u: g for u, g in combined.items()
             if u in pure_chart_map or u in story_map
             or u == _TITLE_UID or u == _TIMESTAMP_UID},
            {_kpi_key(u): g for u, g in combined.items()
             if _kpi_key(u) is not None},
            cols,
        )
        self._schedule_draft_save()

    def _on_move_up(self, uid: str) -> None:
        """Move a chart earlier via the canvas's action bar."""
        self._nudge_card(uid, -1)

    def _on_move_down(self, uid: str) -> None:
        """Move a chart later via the canvas's action bar."""
        self._nudge_card(uid, +1)

    def _nudge_card(self, uid: str, delta: int) -> None:
        """Trade *uid*'s placement with its visual neighbour's.

        Moving in the VISUAL order is what the user means: the card above or
        below on screen, regardless of what order the bridge happens to hold.

        The two cards EXCHANGE their rectangles rather than the board being
        re-flowed. Re-flowing was right when every card was a grid cell, but on a
        free canvas the arrangement is the user's work -- pressing "move down" on
        one card must not quietly re-lay-out the other nine.
        """
        charts = self._active_page_charts()
        kpis = self.bridge.get("kpis", [])
        cols = int(self.bridge.get("grid_cols_n", 2))
        chart_map, kpi_map = self._current_geometry(charts, kpis, cols)
        order = tile_geometry.visual_order(chart_map)
        if uid not in order:
            return
        i = order.index(uid)
        j = i + delta
        if not 0 <= j < len(order):
            return
        other = order[j]
        chart_map[uid], chart_map[other] = chart_map[other], chart_map[uid]

        by_uid = {c[0]: c for c in charts}
        new_order = list(order)
        new_order[i], new_order[j] = new_order[j], new_order[i]
        if all(u in by_uid for u in new_order):
            self.bridge.set("charts", [by_uid[u] for u in new_order])
        self._persist_geometry(chart_map, kpi_map, cols)

    def _on_delete_chart(self, uid: str) -> None:
        """Delete a chart from the dashboard."""
        self._record_board_undo("Remove chart")
        self.bridge.remove_chart(uid)
        self._refresh_charts()

    def _on_note_changed(self, uid: str, text: str) -> None:
        """Handle note changes."""
        self.bridge.set_note(uid, text)

    def _on_style_changed(self, uid: str, style: dict) -> None:
        """Persist a chart's style settings to the bridge -- same pattern
        as _on_note_changed, so styling survives a session save instead
        of only living on the in-memory ChartCard instance."""
        self.bridge.set_chart_meta(uid, display_options=style)

    def _on_open_dataset_refresh(self) -> None:
        """Jump to Backup & Restore's Update Session Dataset workflow."""
        sid = self.bridge.get("editing_session_id")
        if sid:
            self.bridge.set("refresh_target_session_id", sid)
            self.navigate_requested.emit("profile")
        else:
            QMessageBox.information(
                self,
                "Save Session First",
                "Save this dashboard as a session first, or open an existing "
                "saved session, to update its dataset in place.",
            )

    @staticmethod
    def _active_df_matches_session(
        active_df,
        active_hash: str,
        active_file_name: str,
        active_spec: dict,
        session_meta: dict,
        restored_spec: dict,
    ) -> bool:
        """Return True when the currently loaded in-memory DataFrame matches *session_meta*."""
        if active_df is None:
            return False
        try:
            active_rows = int(active_df.height) if hasattr(active_df, "height") else int(len(active_df))
            active_cols = list(getattr(active_df, "columns", []) or [])
        except Exception:
            return False
        if active_rows <= 0:
            return False

        saved_hash = str(session_meta.get("dataset_hash") or "").strip()
        if saved_hash and active_hash and saved_hash == str(active_hash).strip():
            return True

        saved_path = str(restored_spec.get("source_path") or "").strip()
        cur_path = str((active_spec or {}).get("source_path") or "").strip()
        if saved_path and cur_path:
            try:
                same_path = Path(saved_path).expanduser().resolve() == Path(cur_path).expanduser().resolve()
            except OSError:
                same_path = saved_path == cur_path
            saved_sheet = restored_spec.get("sheet_name")
            cur_sheet = (active_spec or {}).get("sheet_name")
            if same_path and saved_sheet == cur_sheet:
                saved_rows = int(session_meta.get("rows_count") or 0)
                saved_cols = int(session_meta.get("cols_count") or 0)
                if (not saved_rows or saved_rows == active_rows) and (
                    not saved_cols or saved_cols == len(active_cols)
                ):
                    return True

        saved_fname = str(session_meta.get("file_name") or "").strip()
        saved_rows = int(session_meta.get("rows_count") or 0)
        saved_cols = int(session_meta.get("cols_count") or 0)
        if saved_fname and active_file_name and saved_fname == active_file_name:
            if saved_rows == active_rows and saved_cols == len(active_cols):
                expected_cols = restored_spec.get("columns")
                if isinstance(expected_cols, dict) and expected_cols:
                    if set(expected_cols.keys()).issubset(set(active_cols)):
                        return True
                else:
                    return True
        return False

    def _show_missing_dataset_notice(
        self,
        sm: dict,
        source_spec: dict,
        *,
        reason: str = "",
        error: str = "",
    ) -> None:
        """Display a non-blocking Tier-3 fallback notice while keeping restored charts visible."""
        from services.session_refresh_service import is_database_source

        expected = str((sm or {}).get("file_name") or (source_spec or {}).get("file_name") or "the original dataset")
        expected_path = str((source_spec or {}).get("source_path") or "").strip()
        is_db = is_database_source(source_spec)
        is_cloud = is_cloud_source(source_spec, getattr(self.bridge, "data_model", None))

        if is_cloud:
            detail = f" ({error})" if error else ""
            self.data_notice.setText(
                f"⚠️ Cloud dataset '{expected}' could not be loaded automatically{detail}. "
                "Charts and settings were restored — click Re-sync / Re-link Cloud to download or reconnect it."
            )
            self.btn_reupload.setText("☁️ Re-sync / Re-link Cloud")
            self.btn_reupload.setToolTip(
                "Re-sync this session from its connected cloud source or pick a cloud file to re-link."
            )
        elif is_db:
            self.data_notice.setText(
                f"⚠️ Database dataset '{expected}' is not cached locally for this session. "
                "Charts and settings were restored in view-only mode — click Refresh Database to reconnect."
            )
            self.btn_reupload.setText("🔄 Refresh Database")
            self.btn_reupload.setToolTip("Open the Database Refresh workflow to reconnect this session.")
        else:
            path_hint = f" (last seen at: {expected_path})" if expected_path else ""
            detail = f" ({error})" if error else ""
            self.data_notice.setText(
                f"⚠️ Dataset '{expected}'{path_hint} could not be loaded automatically{detail}. "
                "Charts and session settings were restored — locate or re-upload the file to make slicers and edits live."
            )
            self.btn_reupload.setText("📂 Locate / Re-upload Dataset")
            self.btn_reupload.setToolTip("Pick the local CSV, Parquet, or Excel file to re-link this session.")
        self.data_notice.setVisible(True)
        self.btn_reupload.setVisible(True)

    def _start_session_autoload(
        self,
        *,
        sid,
        user_id,
        sm: dict,
        source_spec: dict,
        loaded_charts: list,
        override_path: Optional[str] = None,
    ) -> None:
        """Launch non-blocking background dataset load for a restored saved session."""
        self._autoload_token += 1
        token = self._autoload_token
        self._autoload_session_ctx = {
            "sid": sid,
            "user_id": user_id,
            "sm": dict(sm or {}),
            "source_spec": dict(source_spec or {}),
            "loaded_charts": list(loaded_charts or []),
        }
        expected = str(
            (Path(override_path).name if override_path else "")
            or (sm or {}).get("file_name")
            or (source_spec or {}).get("file_name")
            or "dataset"
        )
        self.data_notice.setText(f"Loading dataset '{expected}' in the background…")
        self.data_notice.setVisible(True)
        self.btn_reupload.setVisible(False)

        worker = _SessionAutoLoadWorker(
            token,
            source_spec,
            pipeline_json=str((sm or {}).get("pipeline_json") or "[]"),
            session_meta=sm,
            session_charts=loaded_charts,
            override_path=override_path,
            parent=self,
        )
        worker.finished_result.connect(self._on_session_autoload_done)
        worker.finished.connect(worker.deleteLater)
        self._autoload_worker = worker
        worker.start()

    def _on_session_autoload_done(self, token: int, result: dict) -> None:
        """Handle completion of background session dataset auto-load or manual re-link."""
        if token != self._autoload_token:
            return
        ctx = dict(self._autoload_session_ctx or {})
        sm = ctx.get("sm") or {}
        orig_spec = ctx.get("source_spec") or {}
        sid = ctx.get("sid")
        user_id = ctx.get("user_id")

        if not result.get("ok"):
            self._show_missing_dataset_notice(
                sm,
                orig_spec,
                reason=str(result.get("reason") or ""),
                error=str(result.get("error") or ""),
            )
            return

        df = result.get("df")
        base_df = result.get("base_df")
        polars_ds = result.get("polars_dataset")
        restored_model = result.get("data_model")
        new_spec = result.get("source_spec") or orig_spec
        new_hash = str(result.get("dataset_hash") or "")
        new_uri = str(result.get("dataset_uri") or "")
        warnings = list(result.get("warnings") or [])

        if restored_model is not None and hasattr(self.bridge, "set_data_model"):
            self.bridge.set_data_model(restored_model)
        if df is not None:
            self.bridge.set_df(df, reset_pipeline=False)
            if base_df is not None:
                self.bridge.pipeline.base_df = base_df
            elif not self.bridge.pipeline.steps:
                self.bridge.pipeline.base_df = df
        if polars_ds is not None:
            self.bridge.set_polars_dataset(polars_ds)
        if isinstance(new_spec, dict) and new_spec:
            self.bridge.set("source_spec", new_spec)
        if new_hash:
            self.bridge.set("dataset_hash", new_hash)

        # Best-effort persist updated bundle URI & source_path so the next open is instant.
        if sid and (new_uri or new_spec):
            try:
                from services.database_service import update_session_dataset_link_db
                update_session_dataset_link_db(
                    session_id=sid,
                    user_id=user_id,
                    dataset_uri=new_uri or None,
                    dataset_hash=new_hash or None,
                    source_spec_json=json.dumps(new_spec) if isinstance(new_spec, dict) else None,
                    file_name=str(new_spec.get("file_name") or "") or None if isinstance(new_spec, dict) else None,
                    rows=int(getattr(df, "height", len(df))) if df is not None else None,
                    cols=len(getattr(df, "columns", [])) if df is not None else None,
                )
            except Exception:
                log.debug("Failed to persist refreshed session bundle metadata", exc_info=True)

        if warnings:
            self.data_notice.setText("⚠️ " + " ".join(warnings))
            self.data_notice.setVisible(True)
            self.btn_reupload.setText("📂 Locate / Re-link Dataset")
            self.btn_reupload.setVisible(True)
        else:
            self.data_notice.setVisible(False)
            self.btn_reupload.setVisible(False)

        self._update_cloud_sync_button()
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._refresh_charts()
        self._refresh_kpis()
        self._refresh_slicer_count()
        self._schedule_regen()

    def _on_relink_session_dataset(self) -> None:
        """Tier-3 fallback action: pick a local file in place (or route DB sessions to refresh)."""
        from services.session_refresh_service import is_database_source

        ctx = dict(self._autoload_session_ctx or {})
        spec = dict(self.bridge.get("source_spec") or ctx.get("source_spec") or {})
        if is_database_source(spec):
            self._on_open_dataset_refresh()
            return
        if is_cloud_source(spec, getattr(self.bridge, "data_model", None)):
            from desktop.widgets.cloud_import_dialog import ImportSourceDialog
            dlg = ImportSourceDialog(self, cloud_only=True)
            if dlg.exec() == QDialog.Accepted and getattr(dlg, "local_cache_path", None):
                new_ref = getattr(dlg, "cloud_ref", None)
                if new_ref is not None:
                    spec["kind"] = "cloud"
                    spec["cloud_ref"] = new_ref.to_dict()
                    spec["file_name"] = new_ref.effective_filename()
                    spec["label"] = new_ref.effective_filename()
                    spec["source_path"] = str(dlg.local_cache_path)
                sid = ctx.get("sid") or self.bridge.get("editing_session_id")
                user_id = ctx.get("user_id") or self.bridge.get("user_id")
                sm = ctx.get("sm") or (get_session_meta(sid, user_id) if sid else {}) or {}
                loaded_charts = ctx.get("loaded_charts") or (get_session_charts(sid, user_id) if sid else []) or []
                self._start_session_autoload(
                    sid=sid,
                    user_id=user_id,
                    sm=sm,
                    source_spec=spec,
                    loaded_charts=loaded_charts,
                    override_path=str(dlg.local_cache_path),
                )
            return

        start_dir = ""
        saved_path = str(spec.get("source_path") or "").strip()
        if saved_path:
            try:
                parent = Path(saved_path).expanduser().parent
                if parent.is_dir():
                    start_dir = str(parent)
            except OSError:
                start_dir = ""

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Locate Dataset for Saved Session",
            start_dir,
            "Data Files (*.csv *.parquet *.pq *.xlsx *.xls);;All Files (*)",
        )
        if not file_path:
            return

        sid = ctx.get("sid") or self.bridge.get("editing_session_id")
        user_id = ctx.get("user_id") or self.bridge.get("user_id")
        sm = ctx.get("sm") or (get_session_meta(sid, user_id) if sid else {}) or {}
        loaded_charts = ctx.get("loaded_charts") or (get_session_charts(sid, user_id) if sid else []) or []
        self._start_session_autoload(
            sid=sid,
            user_id=user_id,
            sm=sm,
            source_spec=spec,
            loaded_charts=loaded_charts,
            override_path=file_path,
        )

    # -- Dashboard Cloud Sync ------------------------------------------------

    def _update_cloud_sync_button(self) -> None:
        """Show the header Sync Cloud button whenever the active session is cloud-backed."""
        if not hasattr(self, "btn_sync_cloud"):
            return
        spec = self.bridge.get("source_spec")
        model = getattr(self.bridge, "data_model", None)
        has_cloud = is_cloud_source(spec, model)
        self.btn_sync_cloud.setVisible(has_cloud)
        if has_cloud and not getattr(self, "_cloud_sync_busy", False):
            self.btn_sync_cloud.setEnabled(True)
            self.btn_sync_cloud.setText("Sync Cloud")

    def _resolve_dashboard_cloud_target(self) -> tuple[Optional[dict], Optional[dict]]:
        """Return (single_cloud_ref_dict, compose_spec_dict) from active source_spec or model."""
        spec = self.bridge.get("source_spec")
        if isinstance(spec, dict):
            cref = spec.get("cloud_ref")
            if isinstance(cref, dict) and cref.get("file_id"):
                return dict(cref), None
            cspec = spec.get("compose_spec")
            if isinstance(cspec, dict) and cspec.get("cloud_sources"):
                return None, copy.deepcopy(cspec)
        model = getattr(self.bridge, "data_model", None)
        if model is not None and getattr(model, "tables", None):
            cloud_map = {}
            sources_list = []
            for tname, tmeta in model.tables.items():
                if getattr(tmeta, "is_derived", False):
                    continue
                tcref = getattr(tmeta, "cloud_ref", None)
                src_entry = {
                    "name": tname,
                    "path": str(getattr(tmeta, "source_path", "") or ""),
                    "sheet_name": getattr(tmeta, "sheet_name", None),
                    "separator": getattr(tmeta, "separator", None),
                }
                if isinstance(tcref, dict) and tcref.get("file_id"):
                    cloud_map[tname] = dict(tcref)
                    src_entry["cloud_ref"] = dict(tcref)
                sources_list.append(src_entry)
            if len(cloud_map) == 1 and len(model.tables) == 1:
                return dict(next(iter(cloud_map.values()))), None
            if cloud_map:
                return None, {
                    "mode": "model",
                    "sources": sources_list,
                    "cloud_sources": cloud_map,
                    "default_table": model.default_table,
                }
        return None, None

    def _finish_dashboard_cloud_worker(self) -> None:
        """Cleanly release any active Dashboard cloud sync worker."""
        self._cloud_sync_busy = False
        w = getattr(self, "_dash_cloud_worker", None)
        self._dash_cloud_worker = None
        if w is not None:
            try:
                if w.isRunning():
                    retiring = getattr(self, "_retiring_cloud_workers", None)
                    if retiring is None:
                        retiring = []
                        self._retiring_cloud_workers = retiring
                    retiring.append(w)
                    def _drop_w(tw=w) -> None:
                        try:
                            retiring.remove(tw)
                        except ValueError:
                            pass
                        try:
                            tw.deleteLater()
                        except RuntimeError:
                            pass
                    w.finished.connect(_drop_w)
                    if not w.isRunning():
                        _drop_w()
                else:
                    w.deleteLater()
            except RuntimeError:
                pass
        self._update_cloud_sync_button()

    def _on_sync_cloud(self) -> None:
        """Non-blocking one-click cloud sync directly from the Dashboard header."""
        if getattr(self, "_cloud_sync_busy", False):
            return
        cref_dict, cspec = self._resolve_dashboard_cloud_target()
        if cref_dict is None and cspec is None:
            self._update_cloud_sync_button()
            return

        self._cloud_sync_busy = True
        self.btn_sync_cloud.setEnabled(False)
        self.btn_sync_cloud.setText("Syncing…")
        self.data_notice.setText("☁️ Checking cloud source for updates…")
        self.data_notice.setVisible(True)

        if cref_dict is not None:
            from services.cloud_connectors import CloudFileRef
            from desktop.widgets.cloud_import_dialog import CloudSyncWorker

            ref = CloudFileRef.from_dict(cref_dict)
            worker = CloudSyncWorker(ref, force=True, parent=None)
            worker.status_changed.connect(lambda msg: self.data_notice.setText(f"☁️ {msg}"))
            worker.up_to_date.connect(self._on_dash_cloud_up_to_date)
            worker.downloaded.connect(self._on_dash_cloud_downloaded)
            worker.failed.connect(self._on_dash_cloud_failed)
            self._dash_cloud_worker = worker
            worker.start()
        else:
            from desktop.widgets.cloud_import_dialog import MultiCloudSyncWorker

            worker = MultiCloudSyncWorker(cspec, force=True, parent=None)
            worker.status_changed.connect(lambda msg: self.data_notice.setText(f"☁️ {msg}"))
            worker.up_to_date.connect(self._on_dash_cloud_up_to_date)
            worker.synced.connect(self._on_dash_multi_cloud_synced)
            worker.partial_failed.connect(self._on_dash_multi_cloud_partial_failed)
            worker.failed.connect(self._on_dash_cloud_failed)
            self._dash_cloud_worker = worker
            worker.start()

    def _on_dash_cloud_up_to_date(self, _ref_or_spec) -> None:
        """Handle cloud source already up to date."""
        self._finish_dashboard_cloud_worker()
        self.data_notice.setText("☁️ Cloud source is already up to date.")
        self.data_notice.setVisible(True)
        QTimer.singleShot(3500, lambda: self.data_notice.setVisible(False) if "up to date" in self.data_notice.text() else None)

    def _on_dash_cloud_failed(self, error: str) -> None:
        """Handle Dashboard cloud sync failure without blocking."""
        self._finish_dashboard_cloud_worker()
        self.data_notice.setText(f"⚠️ Cloud sync failed: {error}")
        self.data_notice.setVisible(True)
        QMessageBox.warning(self, "Cloud Sync Error", str(error))

    def _on_dash_cloud_downloaded(self, cloud_ref, local_path: str) -> None:
        """Read newly downloaded cloud file off-thread and apply in place."""
        w = getattr(self, "_dash_cloud_worker", None)
        self._dash_cloud_worker = None
        if w is not None:
            try:
                w.deleteLater()
            except RuntimeError:
                pass
        existing_spec = dict(self.bridge.get("source_spec") or {}) if isinstance(self.bridge.get("source_spec"), dict) else {}
        self._pending_dash_cloud_ref = cloud_ref
        self._pending_dash_cloud_path = local_path
        _sheet_name = existing_spec.get("sheet_name")
        _dm_chk = getattr(self.bridge, "data_model", None)
        _ref_fid = str(getattr(cloud_ref, "file_id", "") or "")
        if _sheet_name is None and _dm_chk is not None and _ref_fid:
            for _tm in getattr(_dm_chk, "tables", {}).values():
                _tc = getattr(_tm, "cloud_ref", None)
                if isinstance(_tc, dict) and str(_tc.get("file_id") or "") == _ref_fid and getattr(_tm, "sheet_name", None) is not None:
                    _sheet_name = _tm.sheet_name
                    break
        self._pending_dash_sheet_name = _sheet_name
        self.data_notice.setText("☁️ Applying synced cloud dataset…")

        reader = _DashboardCloudReadWorker(local_path, sheet_name=self._pending_dash_sheet_name, parent=None)
        reader.loaded.connect(self._on_dash_cloud_frame_loaded)
        reader.failed.connect(self._on_dash_cloud_failed)
        reader.finished.connect(reader.deleteLater)
        self._dash_cloud_read_worker = reader
        reader.start()

    def _on_dash_cloud_frame_loaded(self, df, polars_ds, new_spec: dict) -> None:
        """Apply synced single-file cloud DataFrame in place and refresh Dashboard."""
        from services.session_refresh_service import infer_format_from_name, redact_source_spec

        cloud_ref = getattr(self, "_pending_dash_cloud_ref", None)
        local_path = str(getattr(self, "_pending_dash_cloud_path", "") or "")
        sheet_name = getattr(self, "_pending_dash_sheet_name", None)
        existing_spec = dict(self.bridge.get("source_spec") or {}) if isinstance(self.bridge.get("source_spec"), dict) else {}
        saved_sem = existing_spec.get("_semantic_catalog")

        display_name = (
            cloud_ref.effective_filename()
            if cloud_ref is not None
            else str(existing_spec.get("file_name") or Path(local_path).name or "dataset")
        )
        raw_spec = {
            **existing_spec,
            **(new_spec if isinstance(new_spec, dict) else {}),
            "kind": "cloud",
            "format": infer_format_from_name(display_name),
            "file_name": display_name,
            "label": display_name,
            "source_path": local_path or existing_spec.get("source_path", ""),
        }
        if sheet_name is not None:
            raw_spec["sheet_name"] = sheet_name
        if cloud_ref is not None:
            raw_spec["cloud_ref"] = cloud_ref.to_dict()
        updated_spec = redact_source_spec(raw_spec, df=df)
        if saved_sem is not None:
            updated_spec["_semantic_catalog"] = saved_sem
        self.bridge.set("source_spec", updated_spec)

        model = getattr(self.bridge, "data_model", None)
        out_df = df
        if model is not None and getattr(model, "tables", None):
            ref_fid = str(getattr(cloud_ref, "file_id", "") or "")
            target_tbl = ""
            if ref_fid:
                for tname, tmeta in model.tables.items():
                    tcref = getattr(tmeta, "cloud_ref", None)
                    if isinstance(tcref, dict) and str(tcref.get("file_id") or "") == ref_fid:
                        target_tbl = tname
                        break
            if not target_tbl:
                target_tbl = str(self.bridge.get("active_model_table") or model.default_table or "")
            if target_tbl and target_tbl in model.tables:
                self.bridge.pipeline.base_dfs[target_tbl] = df
                if target_tbl == model.default_table:
                    self.bridge.pipeline.base_df = df
                if self.bridge.pipeline.steps:
                    replayed, _errs = self.bridge.pipeline.replay(
                        df, data_model=model, active_table=target_tbl, target_table=target_tbl
                    )
                    if replayed is not None:
                        out_df = replayed
                model.set_frame(target_tbl, out_df)
                if cloud_ref is not None:
                    model.tables[target_tbl].cloud_ref = cloud_ref.to_dict()
                if local_path:
                    model.tables[target_tbl].source_path = local_path
                try:
                    from services.derived_table_service import recompute_derived_tables
                    recompute_derived_tables(model)
                except Exception:
                    log.debug("recompute_derived_tables failed after dashboard cloud sync", exc_info=True)
                active_tbl = str(self.bridge.get("active_model_table") or model.default_table or "")
                active_df = model.get_frame(active_tbl) if active_tbl in model.tables else out_df
                self.bridge.set_df(active_df if active_df is not None else out_df, reset_pipeline=False)
                self.bridge.data_model_changed.emit(model)
                self.bridge.state_changed.emit("model_table_updated", target_tbl)
            else:
                self.bridge.set_df(out_df, reset_pipeline=False)
        else:
            self.bridge.pipeline.base_df = df
            if self.bridge.pipeline.steps:
                replayed, _errs = self.bridge.pipeline.replay(df)
                if replayed is not None:
                    out_df = replayed
            if polars_ds is not None and not self.bridge.pipeline.steps:
                self.bridge.set_polars_dataset(polars_ds)
            self.bridge.set_df(out_df, reset_pipeline=False)

        self._finish_dashboard_cloud_worker()
        self.data_notice.setVisible(False)
        self.btn_reupload.setVisible(False)
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._refresh_charts()
        self._refresh_kpis()
        self._refresh_slicer_count()
        self._schedule_regen()

    def _on_dash_multi_cloud_partial_failed(self, updated_spec: dict, changed_names: list, table_errors: dict) -> None:
        """Apply updated cloud tables on Dashboard while warning about failed ones."""
        err_summary = "; ".join(f"{k}: {v}" for k, v in list((table_errors or {}).items())[:3])
        if changed_names:
            self.data_notice.setText(f"⚠️ Partial sync ({len(table_errors)} error(s)) — updating synced tables…")
            self._on_dash_multi_cloud_synced(updated_spec, changed_names)
            QMessageBox.warning(
                self,
                "Partial Cloud Sync",
                f"Updated {', '.join(changed_names)}, but some cloud tables could not sync:\n{err_summary}",
            )
        else:
            self._on_dash_cloud_failed(err_summary or "One or more cloud tables failed to sync.")

    def _on_dash_multi_cloud_synced(self, updated_spec: dict, changed_names: list) -> None:
        """Re-compose multi-source cloud model off-thread and apply in place."""
        from services.dataset_composer import ComposeSource
        from desktop.workers import DatasetComposeWorker

        w = getattr(self, "_dash_cloud_worker", None)
        self._dash_cloud_worker = None
        if w is not None:
            try:
                w.deleteLater()
            except RuntimeError:
                pass

        def _to_cs(item):
            if isinstance(item, ComposeSource):
                return item
            if isinstance(item, dict):
                return ComposeSource(
                    name=str(item.get("name") or ""),
                    path=Path(str(item.get("path") or "")),
                    sheet_name=item.get("sheet_name"),
                    separator=item.get("separator"),
                )
            return item

        rebuilt = dict(updated_spec)
        mode = str(rebuilt.get("mode") or "union").lower()
        if mode in ("union", "model") and isinstance(rebuilt.get("sources"), list):
            rebuilt["sources"] = [_to_cs(s) for s in rebuilt["sources"]]
        elif mode == "join":
            if rebuilt.get("fact_source") is not None:
                rebuilt["fact_source"] = _to_cs(rebuilt["fact_source"])
            if isinstance(rebuilt.get("join_configs"), list):
                rebuilt["join_configs"] = [
                    {**jc, "dim_source": _to_cs(jc["dim_source"])} if isinstance(jc, dict) and jc.get("dim_source") is not None else jc
                    for jc in rebuilt["join_configs"]
                ]

        existing_model = getattr(self.bridge, "data_model", None)
        if mode == "model" and existing_model is not None and getattr(existing_model, "tables", None):
            changed_set = {str(x) for x in (changed_names or [])}
            preloaded = {}
            for _tn, _tm in existing_model.tables.items():
                if getattr(_tm, "is_derived", False) or _tn in changed_set:
                    continue
                _f = existing_model.get_frame(_tn)
                if _f is not None:
                    preloaded[_tn] = _f
            if preloaded:
                rebuilt["preloaded_frames"] = preloaded

        self._pending_dash_compose_spec = updated_spec
        self._pending_dash_compose_model = None
        self._pending_dash_compose_polars = None
        self.data_notice.setText(f"☁️ Re-composing updated cloud sources ({', '.join(changed_names[:3])})…")

        worker = DatasetComposeWorker(rebuilt, None)
        worker.model_ready.connect(lambda m: setattr(self, "_pending_dash_compose_model", m))
        worker.polars_ready.connect(lambda ds: setattr(self, "_pending_dash_compose_polars", ds))
        worker.finished_ok.connect(self._on_dash_multi_cloud_recompose_done)
        worker.failed.connect(self._on_dash_cloud_failed)
        worker.finished.connect(worker.deleteLater)
        self._dash_compose_worker = worker
        worker.start()

    def _on_dash_multi_cloud_recompose_done(self, df, _summary: str, label: str) -> None:
        """Apply multi-source cloud re-composition in place and refresh Dashboard."""
        from services.session_refresh_service import redact_source_spec

        existing_spec = dict(self.bridge.get("source_spec") or {}) if isinstance(self.bridge.get("source_spec"), dict) else {}
        saved_sem = existing_spec.get("_semantic_catalog")
        raw_cspec = getattr(self, "_pending_dash_compose_spec", None) or {}
        new_model = getattr(self, "_pending_dash_compose_model", None)
        new_polars = getattr(self, "_pending_dash_compose_polars", None)
        self._pending_dash_compose_model = None
        self._pending_dash_compose_polars = None

        updated_spec = redact_source_spec({
            **existing_spec,
            "kind": "compose",
            "compose_spec": raw_cspec,
        }, df=df)
        if saved_sem is not None:
            updated_spec["_semantic_catalog"] = saved_sem
        self.bridge.set("source_spec", updated_spec)

        existing_model = getattr(self.bridge, "data_model", None)
        out_df = df
        if existing_model is not None and getattr(existing_model, "tables", None) and new_model is not None:
            for tname, tmeta in list(existing_model.tables.items()):
                if getattr(tmeta, "is_derived", False):
                    continue
                if tname in getattr(new_model, "tables", {}):
                    fresh_df = new_model.get_frame(tname)
                    if fresh_df is None:
                        continue
                    self.bridge.pipeline.base_dfs[tname] = fresh_df
                    if tname == existing_model.default_table:
                        self.bridge.pipeline.base_df = fresh_df
                    replayed = fresh_df
                    if self.bridge.pipeline.steps:
                        r_df, _errs = self.bridge.pipeline.replay(
                            fresh_df, data_model=existing_model, active_table=tname, target_table=tname
                        )
                        if r_df is not None:
                            replayed = r_df
                    existing_model.set_frame(tname, replayed)
                    _ntm = new_model.tables.get(tname)
                    if _ntm is not None and getattr(_ntm, "source_path", ""):
                        tmeta.source_path = _ntm.source_path
                    _cmap = (raw_cspec.get("cloud_sources") if isinstance(raw_cspec, dict) else None) or {}
                    if isinstance(_cmap.get(tname), dict):
                        tmeta.cloud_ref = dict(_cmap[tname])
            try:
                from services.derived_table_service import recompute_derived_tables
                recompute_derived_tables(existing_model)
            except Exception:
                log.debug("recompute_derived_tables failed after dashboard multi-cloud sync", exc_info=True)
            active_tbl = str(self.bridge.get("active_model_table") or existing_model.default_table or "")
            active_df = existing_model.get_frame(active_tbl) if active_tbl in existing_model.tables else existing_model.default_frame()
            if active_df is not None:
                out_df = active_df
            self.bridge.set_df(out_df, reset_pipeline=False)
            self.bridge.data_model_changed.emit(existing_model)
            self.bridge.state_changed.emit("model_table_updated", active_tbl)
        else:
            if new_model is not None:
                self.bridge.set_data_model(new_model)
            self.bridge.pipeline.base_df = df
            if self.bridge.pipeline.steps:
                replayed, _errs = self.bridge.pipeline.replay(df)
                if replayed is not None:
                    out_df = replayed
            if new_polars is not None and not self.bridge.pipeline.steps:
                self.bridge.set_polars_dataset(new_polars)
            self.bridge.set_df(out_df, reset_pipeline=False)

        self._finish_dashboard_cloud_worker()
        self.data_notice.setVisible(False)
        self.btn_reupload.setVisible(False)
        self._rendered_uids = None
        self._rendered_fig_sigs = {}
        self._refresh_charts()
        self._refresh_kpis()
        self._refresh_slicer_count()
        self._schedule_regen()

    # -- Public API ----------------------------------------------------------

    def refresh(self) -> None:
        """Refresh the page when navigated to."""
        # Consume view_session_id once so round-tripping to Analysis/Upload
        # and back does not clobber in-memory edits with the older DB row.
        view_sid = self.bridge.pop("view_session_id", None)
        view_sname = self.bridge.pop("view_session_name", None)
        if isinstance(view_sid, bool):
            view_sid = None
        if view_sid is not None or view_sname:
            self._viewing_saved = True
            if view_sid is not None:
                self.bridge.set("editing_session_id", view_sid)
            if view_sname:
                self.bridge.set("editing_session_name", view_sname)

        if view_sid is not None or view_sname:
            self._autoload_token += 1
            prev_df = self.bridge.df
            prev_hash = str(self.bridge.get("dataset_hash") or "")
            prev_file_name = str(self.bridge.get("file_name") or "")
            prev_source_spec = dict(self.bridge.get("source_spec") or {})
            self._rendered_uids = None
            self._rendered_fig_sigs = {}
            user_id = self.bridge.get("user_id")
            loaded = get_session_charts(view_sid, user_id)
            sm = get_session_meta(view_sid, user_id) if not loaded else None
            # Fallback: stale/wrong session id (e.g. Qt 0->False) — resolve by name.
            if not loaded and not sm and view_sname:
                try:
                    from services.database_service import get_user_sessions as _get_sessions
                    for row in (_get_sessions(user_id) or []):
                        if str(row[1] or "") == str(view_sname):
                            resolved_sid = row[0]
                            if isinstance(resolved_sid, bool):
                                resolved_sid = int(resolved_sid)
                            if str(resolved_sid) != str(view_sid):
                                view_sid = resolved_sid
                                self.bridge.set("editing_session_id", view_sid)
                                loaded = get_session_charts(view_sid, user_id)
                                sm = get_session_meta(view_sid, user_id)
                            break
                except Exception:
                    log.debug("Session name fallback resolve failed", exc_info=True)
            if loaded:
                # Populate per-chart metadata & chart_type BEFORE emitting charts
                # so Visual Lab sees every restored chart under its chart type.
                for uid, title, fig, desc, ctype, meta in loaded:
                    resolved_ctype = (
                        ctype
                        or (meta.get("chart_type") if isinstance(meta, dict) else "")
                        or (fig.get("chart_type") if isinstance(fig, dict) else "")
                        or ""
                    )
                    self.bridge.set(f"chart_type_{uid}", resolved_ctype)
                    self.bridge.set(f"chart_meta_{uid}", meta)
                    if desc:
                        self.bridge.set_note(uid, desc)
                charts = [(uid, title, fig) for uid, title, fig, *_ in loaded]
                self.bridge.set("charts", charts)

            if sm is None:
                sm = get_session_meta(view_sid, user_id)
            if sm:
                try:
                    self.bridge.pipeline.load_json(sm.get("pipeline_json") or "[]", replace=True)
                    # Restored session snapshot is the current (possibly transformed)
                    # dataset; original pre-transform base is not persisted.
                    # Keep steps for audit/export, but do not assume replay is safe.
                    if self.bridge.pipeline.steps:
                        self.bridge.pipeline.base_df = None
                    else:
                        self.bridge.pipeline.base_df = None  # set after df restore if available
                    self.bridge.pipeline_changed.emit()
                except Exception as exc:
                    log.debug("Failed to load pipeline_json from session %s: %s", view_sid, exc)
                if sm.get("file_name"):
                    self.bridge.set("file_name", sm.get("file_name"))
                try:
                    _loaded_spec = json.loads(sm.get("source_spec_json") or "{}")
                    self.bridge.set("source_spec", _loaded_spec)
                    if isinstance(_loaded_spec, dict) and isinstance(_loaded_spec.get("_semantic_catalog"), dict):
                        try:
                            from services.semantic_model import SemanticCatalog
                            self.bridge.set_semantic_catalog(SemanticCatalog.from_dict(_loaded_spec["_semantic_catalog"]))
                        except Exception:
                            pass
                except Exception:
                    self.bridge.set("source_spec", {})
                try:
                    from services.relationship_model import RelationshipModel
                    self.bridge.set_data_model(RelationshipModel.from_json(sm.get("model_json")))
                except Exception:
                    self.bridge.set_data_model(None)
                self._syncing_widgets = True
                try:
                    self.dash_title.setText(sm.get("dashboard_title", ""))
                    self.session_name.setText(
                        view_sname or sm.get("session_name") or "Saved Session"
                    )
                    layout = sm.get("layout_mode", "portrait")
                    self.layout_mode.setCurrentText(
                        "Landscape" if layout == "landscape" else "Portrait"
                    )
                finally:
                    self._syncing_widgets = False
                try:
                    self.bridge.set("kpis", json.loads(sm.get("kpis_json", "[]")))
                except Exception:
                    self.bridge.set("kpis", [])

                # The column count and the arrangement both have to reach
                # the BRIDGE, not just be read locally: the combo box shows
                # one value and the board reads another, and a re-save
                # without touching the combo then silently reverts to
                # whatever the bridge happened to hold.
                grid_cols_n = max(1, min(4, int(sm.get("grid_cols_n", 2))))
                self.bridge.set("grid_cols_n", grid_cols_n)
                # The saved blob holds per-block placement for chart tiles
                # (keyed by uid) and KPI tiles (keyed by index); put it in
                # the bridge under the key the geometry helpers read, so a
                # re-save keeps the arrangement instead of reverting to an
                # auto-arranged board.
                self.bridge.set("tile_geometry",
                                _load_saved_tiles(sm))

                # Restore the 23-key style dict (colors, typography,
                # layout density) into the bridge, then push those
                # values into the actual widgets -- see
                # _sync_style_widgets_from_bridge for why the second
                # step is necessary and not implied by the first.
                try:
                    saved_style = json.loads(sm.get("export_colours_json", "{}"))
                except (json.JSONDecodeError, TypeError):
                    saved_style = {}
                for key, default in _STYLE_DEFAULTS.items():
                    self.bridge.set(key, saved_style.get(key, default))
                for img_name_key in ("ex_bg_image_name", "ex_chart_image_name",
                                     "ex_kpi_image_name", "ex_title_image_name",
                                     "ex_tab_image_name"):
                    self.bridge.set(img_name_key, saved_style.get(img_name_key, ""))
                saved_preset = str(saved_style.get("ex_preset", "") or "")
                self.bridge.set("ex_preset", saved_preset)
                self._sync_style_widgets_from_bridge()
                # Re-mark the theme the session was saved with, so the
                # gallery shows which one is in effect instead of appearing
                # unselected while its exact colours are on the board.
                if saved_preset in EXPORT_PRESETS:
                    self.preset_gallery.select(saved_preset)
                else:
                    self.preset_gallery.clear()

                # The whole-package restore: reload the DataFrame and the
                # slicers so the reopened board is LIVE, not just pictures.
                # Without this a session reopened after the app closed had
                # figures but no data behind them, so every slicer was dead
                # -- the reported "session gets cleaned / can't filter"
                # bug. Best-effort: if the bundle is missing we still show
                # the stored figures (the pre-bundle behaviour).
                restored_source_spec = self.bridge.get("source_spec") or {}
                self._autoload_session_ctx = {
                    "sid": view_sid,
                    "user_id": user_id,
                    "sm": dict(sm or {}),
                    "source_spec": dict(restored_source_spec),
                    "loaded_charts": list(loaded or []),
                }

                # Tier 1: Reuse already-loaded in-memory dataset if it was not
                # cleared and matches this saved session's dataset identity.
                dataset_loaded = self._active_df_matches_session(
                    prev_df,
                    prev_hash,
                    prev_file_name,
                    prev_source_spec,
                    sm,
                    restored_source_spec,
                )
                if dataset_loaded:
                    if sm.get("dataset_hash"):
                        self.bridge.set("dataset_hash", str(sm.get("dataset_hash")))
                    if not self.bridge.pipeline.steps:
                        self.bridge.pipeline.base_df = prev_df
                    self.data_notice.setVisible(False)
                    self.btn_reupload.setVisible(False)

                # Tier 2a (Option A): Saved Parquet bundle snapshot first.
                if not dataset_loaded:
                    try:
                        from services.session_bundle import (
                            load_frame,
                            load_polars_dataset,
                        )
                        restored_polars = load_polars_dataset(sm.get("dataset_uri", ""))
                        restored_df = load_frame(sm.get("dataset_uri", ""))
                        dataset_loaded = restored_df is not None and len(restored_df) > 0
                        if dataset_loaded:
                            self.bridge.set_df(restored_df, reset_pipeline=False)
                            if sm.get("dataset_hash"):
                                self.bridge.set("dataset_hash", str(sm.get("dataset_hash")))
                            if not self.bridge.pipeline.steps:
                                self.bridge.pipeline.base_df = restored_df
                            if restored_polars is not None:
                                self.bridge.set_polars_dataset(restored_polars)
                            self.data_notice.setVisible(False)
                            self.btn_reupload.setVisible(False)
                    except Exception:
                        log.debug("session bundle dataset restore failed", exc_info=True)
                        dataset_loaded = False

                # Tier 2b: Silent background auto-load from saved local file path
                # or multi-file compose spec (with pipeline replay & schema check).
                if not dataset_loaded:
                    from services.session_refresh_service import is_database_source
                    has_local_target = bool(
                        restored_source_spec.get("source_path")
                        or restored_source_spec.get("file_path")
                        or isinstance(restored_source_spec.get("compose_spec"), dict)
                        or (isinstance(restored_source_spec.get("cloud_ref"), dict) and restored_source_spec["cloud_ref"].get("file_id"))
                    )
                    if has_local_target and not is_database_source(restored_source_spec):
                        self._start_session_autoload(
                            sid=view_sid,
                            user_id=user_id,
                            sm=sm,
                            source_spec=restored_source_spec,
                            loaded_charts=loaded or [],
                        )
                    else:
                        # Tier 3: Fallback prompt (keep charts/settings visible).
                        self._show_missing_dataset_notice(
                            sm,
                            restored_source_spec,
                            reason="no_source_path",
                        )
                try:
                    from services.slicer_service import normalise_all
                    self.bridge.set(
                        "slicers",
                        normalise_all(json.loads(sm.get("slicers_json", "[]"))),
                    )
                except Exception:
                    log.debug("session bundle slicer restore failed",
                              exc_info=True)
                # Pages last: apply_to_bridge mirrors the ACTIVE page's
                # geometry/KPIs/slicers from the persisted maps, so it
                # must run after the single-page fields above. A legacy
                # blob ({}) installs only the Overview bookkeeping and
                # leaves what was just restored intact.
                try:
                    from services import page_state
                    page_state.apply_to_bridge(self.bridge.set,
                                               sm.get("pages_json"))
                except Exception:
                    log.debug("session pages restore failed",
                              exc_info=True)
                # Saved session just hydrated with zero user edits: mark clean
                # so closing or autosave does not create a spurious draft row.
                if getattr(self, "_draft_save_timer", None) is not None:
                    self._draft_save_timer.stop()
                if hasattr(self, "_board_history"):
                    self._board_history.clear()
                if hasattr(self.bridge, "mark_saved"):
                    self.bridge.mark_saved(view_sid, clear_draft_row=True)
        else:
            # Not viewing saved — use current session state (including draft restore)
            editing_name = self.bridge.get("editing_session_name")
            if editing_name:
                self.session_name.setText(editing_name)
            else:
                self.session_name.setText(
                    self.bridge.get("file_name", "Analysis Session")
                )
            dash_title = self.bridge.get("dashboard_title")
            if dash_title is not None and hasattr(self, "dash_title"):
                self._syncing_widgets = True
                try:
                    self.dash_title.setText(str(dash_title or ""))
                    layout = self.bridge.get("layout_mode", "portrait")
                    self.layout_mode.setCurrentText(
                        "Landscape" if layout == "landscape" else "Portrait"
                    )
                    self._sync_style_widgets_from_bridge()
                    preset = str(self.bridge.get("ex_preset", "") or "")
                    if preset in EXPORT_PRESETS and hasattr(self, "preset_gallery"):
                        self.preset_gallery.select(preset)
                finally:
                    self._syncing_widgets = False
            # If resuming a draft whose parquet snapshot was missing/unavailable,
            # auto-load from its saved local source_spec or show the re-link banner.
            draft_charts = self.bridge.get("charts") or []
            if self.bridge.df is None and draft_charts:
                from services.session_refresh_service import is_database_source
                draft_spec = dict(self.bridge.get("source_spec") or {})
                has_local_target = bool(
                    draft_spec.get("source_path")
                    or draft_spec.get("file_path")
                    or isinstance(draft_spec.get("compose_spec"), dict)
                    or (isinstance(draft_spec.get("cloud_ref"), dict) and draft_spec["cloud_ref"].get("file_id"))
                )
                draft_sm = {
                    "file_name": self.bridge.get("file_name") or "",
                    "pipeline_json": self.bridge.pipeline.to_json() if hasattr(self.bridge, "pipeline") else "[]",
                }
                if has_local_target and not is_database_source(draft_spec):
                    self._start_session_autoload(
                        sid=self.bridge.get("editing_session_id"),
                        user_id=self.bridge.get("user_id"),
                        sm=draft_sm,
                        source_spec=draft_spec,
                        loaded_charts=[],
                    )
                else:
                    self._show_missing_dataset_notice(
                        draft_sm,
                        draft_spec,
                        reason="no_source_path",
                    )
            else:
                self.data_notice.setVisible(False)
                self.btn_reupload.setVisible(False)
            # Ensure resumed charts always render cleanly if canvas hasn't painted them yet.
            if draft_charts and not self._rendered_uids:
                self._rendered_uids = None
                self._rendered_fig_sigs = {}
        self._needs_refresh = False
        self._refresh_charts()
        self._refresh_kpis()
        # Navigating to the page must show the real count: a draft restored in
        # the background can hold slicers this page has never seen.
        self._refresh_slicer_count()
        self._refresh_story_ui()
        self._refresh_page_tabs()
        self._update_cloud_sync_button()
