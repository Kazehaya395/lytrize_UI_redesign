"""desktop/widgets/kpi_dialog.py -- The "Add / Edit KPI" form.

Type-driven KPI builder with isolated per-card Sparkline & Appearance tabs and
a real-time preview card (headline metric, scoped trend sparkline, and % delta).

Design invariants:
* Value + trend preview is recomputed asynchronously on a worker thread on every
  change so 500k+ row datasets never block the Qt UI thread.
* Rows are built as explicit label+field pairs so hiding an unused field hides
  its caption cleanly.
* Per-card ``style`` and ``sparkline`` blocks remain empty (omitted from
  ``result_kpi()``) unless explicitly customized or carried on ``existing``, so
  untouched cards follow the board theme automatically.
* Every KPI preserves its ``uid`` across edits (or receives a fresh one from
  ``kpi_service.new_kpi_uid()``).
"""

from __future__ import annotations

import logging
from typing import Optional

import pandas as pd
from PySide6.QtCore import Qt, QObject, QPointF, QRectF, QRunnable, QThreadPool, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QColorDialog, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from services import kpi_service as kpi_svc

log = logging.getLogger(__name__)

_ALLOWED_STYLE_KEYS = (
    "value_color", "label_color", "card_bg", "border_color",
    "border_radius", "val_size", "label_size", "label_upper",
    "val_align", "label_align", "pad", "gap",
)


class _KpiPreviewSignals(QObject):
    ready = Signal(int, object)


# Engine messages are lowercase fragments written for a developer reading a
# traceback ("Pick a column"). The dialog shows them to a user, so each one is
# mapped to a short sentence naming the field to fill in and saying WHY the
# metric needs it. Unknown messages fall back to the generic sentence below --
# never to the raw string.
_FRIENDLY_ERRORS = {
    "pick a column": ("Choose a column", "This KPI type needs a numeric column to calculate."),
    "pick a date column": ("Choose a date column",
                           "This KPI type measures a time span, so it needs a date column."),
    "pick a category column": ("Choose a category column",
                               "Ranking a category needs the column that names the categories."),
    "pick a metric column": ("Choose a metric column",
                             "Ranking a category needs the numeric column to compare."),
    "choose a baseline month in yyyy-mm format": (
        "Set a baseline month",
        "Enter the comparison month as YYYY-MM, for example 2025-01."),
}


def friendly_kpi_error(raw) -> tuple[str, str]:
    """Map an engine error to a ``(title, detail)`` pair fit for the UI.

    Returns ``("", "")`` when *raw* is not an error at all. The engine's own
    wording is never shown verbatim: "Pick a column" as a 28px headline in red
    read like a crash, and an exception's repr would read worse.
    """
    text = str(raw or "").strip()
    if not text.startswith("Err:"):
        return "", ""
    detail = text[len("Err:"):].strip()
    key = detail.lower().rstrip(".")
    if key in _FRIENDLY_ERRORS:
        return _FRIENDLY_ERRORS[key]
    if "no valid values" in key or "no values" in key:
        return ("Nothing to calculate",
                "The selected column has no usable values for this KPI type.")
    if "not numeric" in key:
        return ("That column is not numeric",
                "Pick a numeric column, or switch to a KPI type that counts rows.")
    return ("This KPI can't be calculated yet",
            "Fill in every field the selected KPI type needs, then try again.")


class _KpiPreviewTask(QRunnable):
    """Calculate one debounced KPI preview without blocking the dialog."""

    def __init__(self, revision: int, data, kpi_type: str, args: dict) -> None:
        """Initialize the instance and its state."""
        super().__init__()
        self.revision = revision
        self.data = data
        self.kpi_type = kpi_type
        self.args = dict(args)
        self.signals = _KpiPreviewSignals()

    def run(self) -> None:
        """Run the widget."""
        try:
            value = kpi_svc.calc_kpi(self.data, self.kpi_type, **self.args)
        except Exception:
            log.debug("KPI preview worker failed", exc_info=True)
            value = {"icon": "", "label": "", "value": "Err: calculation failed",
                     "prefix": "", "suffix": ""}
        self.signals.ready.emit(self.revision, value)


def _field_row(label: str, widget: QWidget, tip: str = "", label_w: int = 104) -> QWidget:
    """A label + control pair on one line, as a single hideable widget."""
    row = QWidget()
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(10)
    cap = QLabel(label)
    cap.setFixedWidth(label_w)
    cap.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    cap.setProperty("theme_role", "section")
    lay.addWidget(cap)
    lay.addWidget(widget, 1)
    if tip:
        row.setToolTip(tip)
        widget.setToolTip(tip)
    return row


class KpiDialog(QDialog):
    """Build or edit one KPI card with isolated Sparkline & Appearance settings."""

    def __init__(self, df: pd.DataFrame, parent=None,
                 existing: Optional[dict] = None,
                 calculation_data=None,
                 data_model=None,
                 semantic_catalog=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.setWindowTitle("Edit KPI" if existing else "Add KPI")
        self.setMinimumWidth(580)
        self._df = df
        self._calculation_data = (calculation_data
                                  if calculation_data is not None else df)
        self._data_model = data_model
        self._semantic_catalog = semantic_catalog or (
            getattr(data_model, "semantic_catalog", None) if data_model is not None else None
        )
        self._existing = dict(existing or {})
        self._uid = str(self._existing.get("uid") or kpi_svc.new_kpi_uid())
        self._recipe = dict(self._existing.get("_recipe") or {})
        self._preview_revision = 0
        self._preview_active = False
        self._pending_preview = None
        self._last_preview = None
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._preview_timer.timeout.connect(self._start_preview)
        # A private, single-threaded pool: one preview at a time (so a burst of
        # keystrokes cannot fan out into N concurrent aggregations), but never
        # blocked by the board's own workers.
        self._preview_pool = QThreadPool(self)
        self._preview_pool.setMaxThreadCount(1)

        self._num = kpi_svc.numeric_columns(df)
        self._cat = kpi_svc.category_columns(df)
        detected_dates = kpi_svc.date_columns(df)
        self._detected_dates = list(detected_dates)
        self._dates = detected_dates or [str(c) for c in df.columns]
        self._any = [str(c) for c in df.columns]

        # Isolated per-KPI overrides (kept empty until touched or loaded from existing)
        raw_style = self._existing.get("style")
        self._style_override: dict = {}
        if isinstance(raw_style, dict):
            for key, value in raw_style.items():
                if key in _ALLOWED_STYLE_KEYS and value not in (None, ""):
                    self._style_override[key] = value
        self._style_buttons: dict[str, QPushButton] = {}

        raw_spark = self._existing.get("sparkline")
        self._sparkline_override: dict = (
            dict(raw_spark) if isinstance(raw_spark, dict) else {}
        )
        self._sparkline_dirty = bool(self._sparkline_override)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("kpi_dialog_tabs")
        self.tabs.addTab(self._build_metric_tab(), "Metric && Data")
        self.tabs.addTab(self._build_sparkline_tab(), "Sparkline && Trend")
        self.tabs.addTab(self._build_appearance_tab(), "Card Appearance")
        root.addWidget(self.tabs)

        root.addWidget(self._build_preview())

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok = buttons.button(QDialogButtonBox.Ok)
        self._ok_button = ok
        ok.setEnabled(False)
        ok.setText("Update KPI" if existing else "Add KPI")
        ok.setProperty("kind", "primary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._sync_style_controls_from_override()
        self._sync_sparkline_controls_from_override()
        self._wire()
        self._load_existing()
        self._on_type_changed(self.cb_type.currentText())

    # -- Tab builders -----------------------------------------------------

    def _build_metric_tab(self) -> QWidget:
        """Build metric tab."""
        page = QWidget()
        page.setObjectName("kpi_tab_metric")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)

        self.cb_type = QComboBox()
        self.cb_type.addItems(kpi_svc.KPI_TYPES)
        self.cb_type.setToolTip("What the card measures. Each type asks\n"
                                "only for the fields it actually needs.")
        lay.addWidget(_field_row("KPI type", self.cb_type))

        self.cb_col = QComboBox()
        self.cb_group = QComboBox()
        self.cb_metric = QComboBox()
        self.cb_date = QComboBox()
        self.cb_value = QComboBox()
        self.cb_value.setEditable(True)
        self.le_period = QLineEdit()
        self.le_period.setPlaceholderText("e.g. 2024-01")
        self.cb_semantic_metric = QComboBox()
        if self._semantic_catalog is not None:
            for _m in self._semantic_catalog.list_metrics():
                self.cb_semantic_metric.addItem(f"📐 {_m.name}", _m.id)
        if self.cb_semantic_metric.count() == 0:
            self.cb_semantic_metric.addItem("(No saved metrics — create in Data Studio → Metrics)", "")
        self.le_formula = QLineEdit()
        self.le_formula.setPlaceholderText("SUM(Exited) / COUNT_ROWS() * 100  or  `Revenue` / `Units`")
        self.le_label = QLineEdit()
        self.le_label.setPlaceholderText("Leave blank for an automatic label")

        # A headline number has to fit the card: 73,937,969.98 is twelve
        # characters and unreadable at a glance. "Auto" keeps every digit.
        self.cb_unit = QComboBox()
        try:
            from modules.kpi_units import UNITS as _UNITS
        except Exception:                      # pragma: no cover - import shim
            _UNITS = (("Auto", "auto"), ("Thousands (K)", "K"),
                      ("Millions (M)", "M"), ("Billions (B)", "B"),
                      ("Trillions (T)", "T"))
        for _t, _v in _UNITS:
            self.cb_unit.addItem(_t, _v)
        self.cb_unit.setToolTip(
            "Show the value in K / M / B / T.\n"
            "Auto keeps every digit. The exact number stays on the card's "
            "tooltip.")

        self.rows = {
            "col": _field_row("Column", self.cb_col,
                              "The numeric column to measure."),
            "group_col": _field_row("Category", self.cb_group,
                                    "The column the measure is split by."),
            "metric_col": _field_row("Metric", self.cb_metric,
                                     "The numeric column to total per category."),
            "filter_col": _field_row("Date", self.cb_date,
                                     "The date column the periods are cut from."),
            "filter_val": _field_row("Value", self.cb_value,
                                     "The category whose share is shown."),
            "baseline_period": _field_row("Baseline", self.le_period,
                                          "The baseline month. The card reports "
                                          "the month AFTER it."),
            "metric_id": _field_row("Model Metric", self.cb_semantic_metric,
                                    "Pick a reusable semantic metric defined in Data Studio → Metrics."),
            "formula": _field_row("Formula", self.le_formula,
                                  "Aggregate or arithmetic formula, e.g. SUM(Exited) / COUNT_ROWS() * 100."),
        }
        for r in self.rows.values():
            lay.addWidget(r)
        lay.addWidget(_field_row("Label", self.le_label))
        lay.addStretch(1)
        return page

    def _build_sparkline_tab(self) -> QWidget:
        """Build sparkline tab."""
        page = QWidget()
        page.setObjectName("kpi_tab_sparkline")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)

        hint = QLabel(
            "Configure how this KPI's trend sparkline and period-over-period "
            "delta are calculated and coloured. Scoped automatically to this "
            "KPI's category/formula.")
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 11px; color: palette(dark);")
        lay.addWidget(hint)

        vis_row = QWidget()
        vis_lay = QHBoxLayout(vis_row)
        vis_lay.setContentsMargins(0, 0, 0, 0)
        vis_lay.setSpacing(16)
        self.chk_spark_enabled = QCheckBox("Show Sparkline")
        self.chk_spark_enabled.setChecked(True)
        self.chk_spark_delta = QCheckBox("Show % Delta")
        self.chk_spark_delta.setChecked(True)
        self.chk_spark_invert = QCheckBox("Lower is Better (Fraud / Cost)")
        self.chk_spark_invert.setToolTip(
            "Invert positive/negative meaning so decreases show green and "
            "increases show red.")
        vis_lay.addWidget(self.chk_spark_enabled)
        vis_lay.addWidget(self.chk_spark_delta)
        vis_lay.addWidget(self.chk_spark_invert)
        vis_lay.addStretch()
        lay.addWidget(_field_row("Visibility", vis_row))

        shape_row = QWidget()
        shape_lay = QHBoxLayout(shape_row)
        shape_lay.setContentsMargins(0, 0, 0, 0)
        shape_lay.setSpacing(10)
        self.cb_spark_type = QComboBox()
        self.cb_spark_type.addItem("Line", "line")
        self.cb_spark_type.addItem("Shaded Area", "area")
        self.cb_spark_type.addItem("Columns", "column")
        self.chk_spark_smooth = QCheckBox("Smooth curve")
        self.chk_spark_smooth.setChecked(True)
        self.sp_spark_width = QDoubleSpinBox()
        self.sp_spark_width.setRange(1.0, 5.0)
        self.sp_spark_width.setSingleStep(0.2)
        self.sp_spark_width.setDecimals(1)
        self.sp_spark_width.setSuffix(" px")
        self.sp_spark_width.setValue(2.3)
        shape_lay.addWidget(self.cb_spark_type, 1)
        shape_lay.addWidget(self.chk_spark_smooth)
        lbl_w = QLabel("Stroke")
        lbl_w.setStyleSheet("font-size: 11px; color: palette(dark);")
        shape_lay.addWidget(lbl_w)
        shape_lay.addWidget(self.sp_spark_width)
        lay.addWidget(_field_row("Chart style", shape_row))

        axis_row = QWidget()
        axis_lay = QHBoxLayout(axis_row)
        axis_lay.setContentsMargins(0, 0, 0, 0)
        axis_lay.setSpacing(10)
        self.cb_spark_date = QComboBox()
        self.cb_spark_date.addItem("Auto-detect date column", "")
        date_pool = list(dict.fromkeys(self._detected_dates + self._any))
        for c in date_pool:
            self.cb_spark_date.addItem(str(c), str(c))
        self.cb_spark_granularity = QComboBox()
        for text, code in (
            ("Auto buckets", "auto"),
            ("Daily", "day"),
            ("Weekly", "week"),
            ("Monthly", "month"),
            ("Quarterly", "quarter"),
            ("Yearly", "year"),
        ):
            self.cb_spark_granularity.addItem(text, code)
        axis_lay.addWidget(self.cb_spark_date, 2)
        axis_lay.addWidget(self.cb_spark_granularity, 1)
        lay.addWidget(_field_row("Time axis", axis_row))

        col_row = QWidget()
        col_lay = QHBoxLayout(col_row)
        col_lay.setContentsMargins(0, 0, 0, 0)
        col_lay.setSpacing(10)
        self.cb_spark_color_mode = QComboBox()
        self.cb_spark_color_mode.addItem(
            "Smart Auto (Red if negative or trending down)", "auto")
        self.cb_spark_color_mode.addItem(
            "Inverted Auto (Red if positive / trending up)", "invert")
        self.cb_spark_color_mode.addItem("Custom Colour", "custom")
        self.btn_spark_color = QPushButton()
        self.btn_spark_color.setFixedSize(56, 26)
        self.btn_spark_color.setCursor(Qt.PointingHandCursor)
        self.btn_spark_color.setToolTip("Pick a custom sparkline colour.")
        self.btn_spark_color.clicked.connect(self._pick_spark_color)
        col_lay.addWidget(self.cb_spark_color_mode, 1)
        col_lay.addWidget(self.btn_spark_color)
        lay.addWidget(_field_row("Colour rule", col_row))

        mk_row = QWidget()
        mk_lay = QHBoxLayout(mk_row)
        mk_lay.setContentsMargins(0, 0, 0, 0)
        mk_lay.setSpacing(14)
        self.chk_marker_high = QCheckBox("High peak")
        self.chk_marker_low = QCheckBox("Low trough")
        self.chk_marker_last = QCheckBox("Latest point")
        self.chk_marker_last.setChecked(True)
        mk_lay.addWidget(self.chk_marker_high)
        mk_lay.addWidget(self.chk_marker_low)
        mk_lay.addWidget(self.chk_marker_last)
        mk_lay.addStretch()
        btn_reset_spark = QPushButton("Reset Trend")
        btn_reset_spark.setToolTip("Restore default Smart Auto sparkline settings.")
        btn_reset_spark.clicked.connect(self._reset_sparkline_override)
        mk_lay.addWidget(btn_reset_spark)
        lay.addWidget(_field_row("Markers", mk_row))

        lay.addStretch(1)
        return page

    def _build_appearance_tab(self) -> QWidget:
        """Build appearance tab."""
        style_box = QFrame()
        style_box.setObjectName("kpi_style_override")
        style_lay = QVBoxLayout(style_box)
        style_lay.setContentsMargins(14, 14, 14, 14)
        style_lay.setSpacing(10)

        style_hint = QLabel(
            "Appearance overrides apply to THIS KPI card only and will never "
            "change other KPI cards. Leave controls on Auto to inherit the "
            "board theme.")
        style_hint.setWordWrap(True)
        style_hint.setStyleSheet("font-size: 11px; color: palette(dark);")
        style_lay.addWidget(style_hint)

        sw_widget = QWidget()
        style_row = QHBoxLayout(sw_widget)
        style_row.setContentsMargins(0, 0, 0, 0)
        style_row.setSpacing(12)
        for key, text in (
            ("value_color", "Value"),
            ("label_color", "Label"),
            ("card_bg", "Card BG"),
            ("border_color", "Border"),
        ):
            style_row.addWidget(self._make_swatch(key, text))
        style_row.addStretch()
        btn_reset_style = QPushButton("Reset Appearance")
        btn_reset_style.setToolTip(
            "Clear all per-card overrides on this KPI and follow the board theme.")
        btn_reset_style.clicked.connect(self._reset_style_override)
        style_row.addWidget(btn_reset_style)
        style_lay.addWidget(_field_row("Colours", sw_widget))

        typo_widget = QWidget()
        typo_lay = QHBoxLayout(typo_widget)
        typo_lay.setContentsMargins(0, 0, 0, 0)
        typo_lay.setSpacing(8)
        self.sp_val_size = QSpinBox()
        self.sp_val_size.setRange(9, 96)
        self.sp_val_size.setSpecialValueText("Auto")
        self.sp_val_size.setSuffix(" px")
        self.sp_val_size.setValue(9)
        self.sp_val_size.setToolTip("Headline value font size (Auto = board theme).")

        self.sp_label_size = QSpinBox()
        self.sp_label_size.setRange(6, 48)
        self.sp_label_size.setSpecialValueText("Auto")
        self.sp_label_size.setSuffix(" px")
        self.sp_label_size.setValue(6)
        self.sp_label_size.setToolTip("KPI label font size (Auto = board theme).")

        self.cb_font = QComboBox()
        self.cb_font.addItem("Auto (board font)", "")
        try:
            from chart_display import available_fonts as _available_fonts
            _FONTS = tuple(f["family"] for f in _available_fonts(prefer=("Inter",)))
        except Exception:                      # pragma: no cover - import shim
            try:
                from font_bundle import bundled_families as _bundled_families
                _FONTS = tuple(_bundled_families())
            except Exception:
                _FONTS = ("Inter", "Lato", "Roboto", "Open Sans", "Arial", "Georgia",
                          "Times New Roman", "Verdana", "Courier New", "Consolas")
        for _f in _FONTS:
            self.cb_font.addItem(_f, _f)
        self.cb_font.setToolTip(
            "Typeface for this card only. Auto follows the board theme.\n"
            "Fonts shipped with Lytrize are embedded in exports, so the card "
            "looks the same offline.")

        self.cb_label_upper = QComboBox()
        self.cb_label_upper.addItem("Auto case", "")
        self.cb_label_upper.addItem("UPPERCASE", "uppercase")
        self.cb_label_upper.addItem("Normal case", "none")

        typo_lay.addWidget(QLabel("Value:"))
        typo_lay.addWidget(self.sp_val_size)
        typo_lay.addWidget(QLabel("Label:"))
        typo_lay.addWidget(self.sp_label_size)
        typo_lay.addWidget(self.cb_label_upper, 1)
        style_lay.addWidget(_field_row("Typography", typo_widget))
        style_lay.addWidget(_field_row("Font family", self.cb_font))
        # The unit picker is a TYPOGRAPHY choice -- it decides how many digits
        # the headline prints -- so it sits with the other type controls. It
        # was created, populated and wired to the store, but never added to a
        # layout: a widget that is never parented is never shown, so "Unit
        # (K,M,B,T)" existed in the code and was invisible on screen. Every
        # later "the unit is still missing" was this one missing addWidget.
        style_lay.addWidget(_field_row("Value unit", self.cb_unit,
                                       "Shorten the headline number to "
                                       "K / M / B / T. Auto keeps every digit."))

        align_widget = QWidget()
        align_lay = QHBoxLayout(align_widget)
        align_lay.setContentsMargins(0, 0, 0, 0)
        align_lay.setSpacing(8)
        self.cb_val_align = QComboBox()
        for t, v in (("Auto", ""), ("Left", "left"), ("Center", "center"), ("Right", "right")):
            self.cb_val_align.addItem(t, v)
        self.cb_label_align = QComboBox()
        for t, v in (("Auto", ""), ("Left", "left"), ("Center", "center"), ("Right", "right")):
            self.cb_label_align.addItem(t, v)
        align_lay.addWidget(QLabel("Value:"))
        align_lay.addWidget(self.cb_val_align, 1)
        align_lay.addWidget(QLabel("Label:"))
        align_lay.addWidget(self.cb_label_align, 1)
        style_lay.addWidget(_field_row("Alignment", align_widget))

        geom_widget = QWidget()
        geom_lay = QHBoxLayout(geom_widget)
        geom_lay.setContentsMargins(0, 0, 0, 0)
        geom_lay.setSpacing(8)
        self.sp_pad = QSpinBox()
        self.sp_pad.setRange(-1, 48)
        self.sp_pad.setSpecialValueText("Auto")
        self.sp_pad.setSuffix(" px")
        self.sp_pad.setValue(-1)
        self.sp_gap = QSpinBox()
        self.sp_gap.setRange(-1, 32)
        self.sp_gap.setSpecialValueText("Auto")
        self.sp_gap.setSuffix(" px")
        self.sp_gap.setValue(-1)
        self.sp_radius = QSpinBox()
        self.sp_radius.setRange(-1, 36)
        self.sp_radius.setSpecialValueText("Auto")
        self.sp_radius.setSuffix(" px")
        self.sp_radius.setValue(-1)
        geom_lay.addWidget(QLabel("Padding:"))
        geom_lay.addWidget(self.sp_pad)
        geom_lay.addWidget(QLabel("Gap:"))
        geom_lay.addWidget(self.sp_gap)
        geom_lay.addWidget(QLabel("Radius:"))
        geom_lay.addWidget(self.sp_radius)
        style_lay.addWidget(_field_row("Box & Shape", geom_widget))

        style_lay.addStretch(1)
        return style_box

    # -- Style & Sparkline helpers ----------------------------------------

    def _make_swatch(self, key: str, text: str) -> QWidget:
        """Build swatch."""
        wrap = QWidget()
        v = QVBoxLayout(wrap)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        btn = QPushButton()
        btn.setFixedSize(48, 24)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(f"Pick a colour for this card's {text.lower()}.")
        btn.clicked.connect(lambda: self._pick_style_color(key))
        label = QLabel(text)
        label.setAlignment(Qt.AlignCenter)
        label.setStyleSheet("font-size: 10px; color: palette(dark);")
        v.addWidget(btn)
        v.addWidget(label)
        self._style_buttons[key] = btn
        self._refresh_swatch(key)
        return wrap

    def _refresh_swatch(self, key: str) -> None:
        """Refresh swatch."""
        btn = self._style_buttons[key]
        value = str(self._style_override.get(key) or "")
        if value:
            btn.setStyleSheet(
                f"background:{value}; border: 1px solid palette(mid);"
                " border-radius: 4px;")
            btn.setText("")
        else:
            btn.setStyleSheet(
                "background: transparent; border: 1px dashed palette(mid);"
                " border-radius: 4px; font-size: 10px;")
            btn.setText("Auto")

    def _pick_style_color(self, key: str) -> None:
        """Open a picker to select style color."""
        current = str(self._style_override.get(key) or "#38bdf8")
        color = QColorDialog.getColor(QColor(current), self)
        if color.isValid():
            self._style_override[key] = color.name()
            self._refresh_swatch(key)
            self._paint_preview_from_last()

    def _sync_style_controls_from_override(self) -> None:
        """Synchronize style controls from override."""
        ov = self._style_override
        widgets = (
            self.sp_val_size, self.sp_label_size, self.cb_label_upper,
            self.cb_val_align, self.cb_label_align, self.sp_pad,
            self.sp_gap, self.sp_radius, self.cb_unit, self.cb_font,
        )
        for w in widgets:
            w.blockSignals(True)
        try:
            _unit_idx = self.cb_unit.findData(str(ov.get("unit") or "auto"))
            self.cb_unit.setCurrentIndex(max(0, _unit_idx))
            _font_idx = self.cb_font.findData(str(ov.get("font_family") or ""))
            self.cb_font.setCurrentIndex(max(0, _font_idx))
            self.sp_val_size.setValue(int(ov["val_size"]) if ov.get("val_size") not in (None, "") else 9)
            self.sp_label_size.setValue(int(ov["label_size"]) if ov.get("label_size") not in (None, "") else 6)
            up = ov.get("label_upper")
            up_code = "uppercase" if up in (True, "uppercase", "true") else ("none" if up in (False, "none", "false") else "")
            idx_u = self.cb_label_upper.findData(up_code)
            self.cb_label_upper.setCurrentIndex(max(0, idx_u))

            idx_va = self.cb_val_align.findData(str(ov.get("val_align") or ""))
            self.cb_val_align.setCurrentIndex(max(0, idx_va))
            idx_la = self.cb_label_align.findData(str(ov.get("label_align") or ""))
            self.cb_label_align.setCurrentIndex(max(0, idx_la))

            self.sp_pad.setValue(int(ov["pad"]) if ov.get("pad") not in (None, "") else -1)
            self.sp_gap.setValue(int(ov["gap"]) if ov.get("gap") not in (None, "") else -1)
            self.sp_radius.setValue(int(ov["border_radius"]) if ov.get("border_radius") not in (None, "") else -1)
        finally:
            for w in widgets:
                w.blockSignals(False)
        for key in self._style_buttons:
            self._refresh_swatch(key)

    def _on_style_widget_changed(self) -> None:
        """Handle the style widget changed event."""
        def _put(key: str, val) -> None:
            if val in (None, ""):
                self._style_override.pop(key, None)
            else:
                self._style_override[key] = val

        _put("val_size", self.sp_val_size.value() if self.sp_val_size.value() > 9 else None)
        _put("label_size", self.sp_label_size.value() if self.sp_label_size.value() > 6 else None)
        up_data = self.cb_label_upper.currentData()
        _put("label_upper", (up_data == "uppercase") if up_data in ("uppercase", "none") else None)
        _put("unit", self.cb_unit.currentData() if self.cb_unit.currentData() != "auto" else None)
        _put("font_family", self.cb_font.currentData() or None)
        _put("val_align", self.cb_val_align.currentData() or None)
        _put("label_align", self.cb_label_align.currentData() or None)
        _put("pad", self.sp_pad.value() if self.sp_pad.value() >= 0 else None)
        _put("gap", self.sp_gap.value() if self.sp_gap.value() >= 0 else None)
        _put("border_radius", self.sp_radius.value() if self.sp_radius.value() >= 0 else None)
        self._paint_preview_from_last()

    def _reset_style_override(self) -> None:
        """Reset style override."""
        self._style_override.clear()
        self._sync_style_controls_from_override()
        self._paint_preview_from_last()

    def _refresh_spark_color_btn(self) -> None:
        """Refresh spark color btn."""
        mode = self.cb_spark_color_mode.currentData()
        col = str(self._sparkline_override.get("line_color") or "#38bdf8")
        if mode == "custom":
            self.btn_spark_color.setEnabled(True)
            self.btn_spark_color.setStyleSheet(
                f"background:{col}; border: 1px solid palette(mid); border-radius: 4px;")
            self.btn_spark_color.setText("")
        else:
            self.btn_spark_color.setEnabled(False)
            self.btn_spark_color.setStyleSheet(
                "background: transparent; border: 1px dashed palette(mid);"
                " border-radius: 4px; font-size: 10px;")
            self.btn_spark_color.setText("Auto")

    def _pick_spark_color(self) -> None:
        """Open a picker to select spark color."""
        current = str(self._sparkline_override.get("line_color") or "#38bdf8")
        color = QColorDialog.getColor(QColor(current), self)
        if color.isValid():
            self._sparkline_override["line_color"] = color.name()
            self._sparkline_override["color_mode"] = "custom"
            self._sparkline_dirty = True
            idx = self.cb_spark_color_mode.findData("custom")
            if idx >= 0:
                self.cb_spark_color_mode.blockSignals(True)
                self.cb_spark_color_mode.setCurrentIndex(idx)
                self.cb_spark_color_mode.blockSignals(False)
            self._refresh_spark_color_btn()
            self._paint_preview_from_last()

    def _sync_sparkline_controls_from_override(self) -> None:
        """Synchronize sparkline controls from override."""
        sp = self._sparkline_override
        widgets = (
            self.chk_spark_enabled, self.chk_spark_delta, self.chk_spark_invert,
            self.cb_spark_type, self.chk_spark_smooth, self.sp_spark_width,
            self.cb_spark_date, self.cb_spark_granularity,
            self.cb_spark_color_mode, self.chk_marker_high,
            self.chk_marker_low, self.chk_marker_last,
        )
        for w in widgets:
            w.blockSignals(True)
        try:
            self.chk_spark_enabled.setChecked(sp.get("enabled", True) is not False)
            self.chk_spark_delta.setChecked(sp.get("show_delta", True) is not False)
            inv = bool(sp.get("invert_polarity") or self._recipe.get("invert_polarity"))
            self.chk_spark_invert.setChecked(inv)

            idx_t = self.cb_spark_type.findData(str(sp.get("type") or "line"))
            self.cb_spark_type.setCurrentIndex(max(0, idx_t))
            self.chk_spark_smooth.setChecked(sp.get("smooth", True) is not False)
            self.sp_spark_width.setValue(float(sp.get("line_width") or 2.3))

            dcol = str(sp.get("date_col") or self._recipe.get("trend_date_col") or "")
            idx_d = self.cb_spark_date.findData(dcol)
            self.cb_spark_date.setCurrentIndex(max(0, idx_d))

            gran = str(sp.get("granularity") or self._recipe.get("trend_granularity") or "auto")
            idx_g = self.cb_spark_granularity.findData(gran)
            self.cb_spark_granularity.setCurrentIndex(max(0, idx_g))

            cmode = str(sp.get("color_mode") or "auto")
            idx_c = self.cb_spark_color_mode.findData(cmode)
            self.cb_spark_color_mode.setCurrentIndex(max(0, idx_c))

            self.chk_marker_high.setChecked(bool(sp.get("marker_high", False)))
            self.chk_marker_low.setChecked(bool(sp.get("marker_low", False)))
            self.chk_marker_last.setChecked(sp.get("marker_last", True) is not False)
        finally:
            for w in widgets:
                w.blockSignals(False)
        self._refresh_spark_color_btn()

    def _collect_sparkline_dict(self) -> dict:
        """Collect sparkline dict."""
        mode = str(self.cb_spark_color_mode.currentData() or "auto")
        line_col = str(self._sparkline_override.get("line_color") or "#38bdf8")
        return {
            "enabled": bool(self.chk_spark_enabled.isChecked()),
            "show_delta": bool(self.chk_spark_delta.isChecked()),
            "invert_polarity": bool(self.chk_spark_invert.isChecked()),
            "type": str(self.cb_spark_type.currentData() or "line"),
            "smooth": bool(self.chk_spark_smooth.isChecked()),
            "line_width": round(float(self.sp_spark_width.value()), 1),
            "date_col": str(self.cb_spark_date.currentData() or "") or None,
            "granularity": str(self.cb_spark_granularity.currentData() or "auto"),
            "color_mode": mode,
            "line_color": line_col if mode == "custom" else "",
            "marker_high": bool(self.chk_marker_high.isChecked()),
            "marker_low": bool(self.chk_marker_low.isChecked()),
            "marker_last": bool(self.chk_marker_last.isChecked()),
        }

    def _on_sparkline_changed(self, needs_recalc: bool = False) -> None:
        """Handle the sparkline changed event."""
        self._sparkline_dirty = True
        self._sparkline_override.update(self._collect_sparkline_dict())
        self._refresh_spark_color_btn()
        if needs_recalc:
            self._refresh()
        else:
            self._paint_preview_from_last()

    def _reset_sparkline_override(self) -> None:
        """Reset sparkline override."""
        self._sparkline_override.clear()
        self._sparkline_dirty = False
        self._recipe.pop("trend_date_col", None)
        self._recipe.pop("trend_granularity", None)
        self._recipe.pop("invert_polarity", None)
        self._sync_sparkline_controls_from_override()
        self._refresh()

    # -- Live preview -----------------------------------------------------

    def _build_preview(self) -> QWidget:
        """Build preview."""
        box = QFrame()
        box.setObjectName("kpi_preview")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(4)
        self.lbl_preview_icon = QLabel("")
        self.lbl_preview_icon.setVisible(False)
        self.lbl_preview_label = QLabel("")
        self.lbl_preview_value = QLabel("--")
        self.lbl_preview_spark = QLabel()
        self.lbl_preview_spark.setFixedHeight(34)
        self.lbl_preview_delta = QLabel("")

        self.lbl_preview_label.setStyleSheet("font-size: 12px; color: palette(dark);")
        self.lbl_preview_value.setStyleSheet("font-size: 28px; font-weight: 700;")
        self.lbl_preview_delta.setStyleSheet("font-size: 11px; font-weight: 600;")

        for w in (
            self.lbl_preview_label, self.lbl_preview_value,
            self.lbl_preview_spark, self.lbl_preview_delta,
        ):
            w.setAlignment(Qt.AlignCenter)
            lay.addWidget(w)

        # The error state gets its OWN widget instead of reusing the value
        # label. The engine's message used to be written into
        # lbl_preview_value, which is styled at 28px/700 -- so "Err: Pick a
        # column" appeared as a giant red headline that read like a crash.
        # A muted notice with a title, a plain-language detail line and a
        # warning glyph says the same thing without alarming anyone.
        self.lbl_preview_error = QFrame()
        self.lbl_preview_error.setObjectName("kpi_preview_error")
        err_lay = QHBoxLayout(self.lbl_preview_error)
        err_lay.setContentsMargins(12, 9, 12, 9)
        err_lay.setSpacing(10)
        self.lbl_preview_error_icon = QLabel("\u26a0")
        self.lbl_preview_error_icon.setObjectName("kpi_preview_error_icon")
        self.lbl_preview_error_icon.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        err_txt = QVBoxLayout()
        err_txt.setContentsMargins(0, 0, 0, 0)
        err_txt.setSpacing(2)
        self.lbl_preview_error_title = QLabel("")
        self.lbl_preview_error_title.setObjectName("kpi_preview_error_title")
        self.lbl_preview_error_title.setWordWrap(True)
        self.lbl_preview_error_detail = QLabel("")
        self.lbl_preview_error_detail.setObjectName("kpi_preview_error_detail")
        self.lbl_preview_error_detail.setWordWrap(True)
        err_txt.addWidget(self.lbl_preview_error_title)
        err_txt.addWidget(self.lbl_preview_error_detail)
        err_lay.addWidget(self.lbl_preview_error_icon, 0, Qt.AlignTop)
        err_lay.addLayout(err_txt, 1)
        self.lbl_preview_error.setVisible(False)
        lay.addWidget(self.lbl_preview_error)

        self._preview_box = box
        return box

    def _show_preview_error(self, raw: str) -> None:
        """Replace the headline with a friendly inline warning."""
        title, detail = friendly_kpi_error(raw)
        for w in (self.lbl_preview_label, self.lbl_preview_value,
                  self.lbl_preview_spark, self.lbl_preview_delta):
            w.setVisible(False)
        self.lbl_preview_error_title.setText(title)
        self.lbl_preview_error_detail.setText(detail)
        self.lbl_preview_error.setVisible(True)

    def _hide_preview_error(self) -> None:
        """Hide preview error."""
        if self.lbl_preview_error.isVisible() or not self.lbl_preview_value.isVisible():
            self.lbl_preview_error.setVisible(False)
            for w in (self.lbl_preview_label, self.lbl_preview_value,
                      self.lbl_preview_delta):
                w.setVisible(True)

    def _wire(self) -> None:
        """Connect UI signals for the widget."""
        self.cb_type.currentTextChanged.connect(self._on_type_changed)
        self.cb_group.currentTextChanged.connect(self._on_group_changed)
        for w in (self.cb_col, self.cb_metric, self.cb_date, self.cb_value):
            w.currentTextChanged.connect(lambda _t: self._refresh())
        self.le_period.textChanged.connect(lambda _t: self._refresh())
        self.cb_semantic_metric.currentIndexChanged.connect(lambda _i: self._refresh())
        self.le_formula.textChanged.connect(lambda _t: self._refresh())
        # The label is TEXT ONLY: it is not an input to calc_kpi, and the
        # preview paints it from the value, not the other way round. Routing it
        # through _refresh() re-ran the whole calculation AND the trend walk on
        # every keystroke, blanked the card to "Calculating…" and disabled OK --
        # so renaming a card felt like it was recomputing the dataset.
        self.le_label.textChanged.connect(
            lambda _t: self._on_label_changed(needs_recalc=False))

        # Sparkline controls
        for w in (self.chk_spark_enabled, self.chk_spark_delta,
                  self.chk_spark_smooth, self.chk_marker_high,
                  self.chk_marker_low, self.chk_marker_last):
            w.toggled.connect(lambda _b: self._on_sparkline_changed(needs_recalc=False))
        self.cb_spark_type.currentIndexChanged.connect(
            lambda _i: self._on_sparkline_changed(needs_recalc=False))
        self.cb_spark_color_mode.currentIndexChanged.connect(
            lambda _i: self._on_sparkline_changed(needs_recalc=False))
        self.sp_spark_width.valueChanged.connect(
            lambda _v: self._on_sparkline_changed(needs_recalc=False))

        # Sparkline axis/polarity controls require trend recalculation
        self.chk_spark_invert.toggled.connect(
            lambda _b: self._on_sparkline_changed(needs_recalc=True))
        self.cb_spark_date.currentIndexChanged.connect(
            lambda _i: self._on_sparkline_changed(needs_recalc=True))
        self.cb_spark_granularity.currentIndexChanged.connect(
            lambda _i: self._on_sparkline_changed(needs_recalc=True))

        # Appearance controls
        for sp in (self.sp_val_size, self.sp_label_size, self.sp_pad,
                   self.sp_gap, self.sp_radius):
            sp.valueChanged.connect(lambda _v: self._on_style_widget_changed())
        for cb in (self.cb_label_upper, self.cb_val_align, self.cb_label_align,
                   self.cb_unit, self.cb_font):
            cb.currentIndexChanged.connect(lambda _i: self._on_style_widget_changed())

    @staticmethod
    def _fill(combo: QComboBox, items: list) -> None:
        """Populate the widget."""
        want = combo.currentText()
        texts = [str(i) for i in items]
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(texts)
        if want and want in texts:
            combo.setCurrentText(want)
        combo.blockSignals(False)

    # -- Behaviour ---------------------------------------------------------

    def _load_existing(self) -> None:
        """Load existing."""
        r = self._recipe
        label = str(r.get("kpi_type") or "")
        if label in kpi_svc.KPI_TYPES:
            self.cb_type.setCurrentText(label)
            return
        text = str(self._existing.get("label", "")).lower()
        if text.startswith("avg") or text.startswith("mean"):
            self.cb_type.setCurrentText("Average (Mean)")
        elif text.startswith("min"):
            self.cb_type.setCurrentText("Minimum Value")
        elif text.startswith("max"):
            self.cb_type.setCurrentText("Maximum Value")
        elif text.startswith("count") or "record" in text:
            self.cb_type.setCurrentText("Count (Rows)")
        else:
            self.cb_type.setCurrentText("Total (Sum)")

    def _on_group_changed(self, _text: str) -> None:
        """Handle the group changed event."""
        self._reload_values()
        self._refresh()

    def _reload_values(self) -> None:
        """Perform reload values."""
        col = self.cb_group.currentText()
        if not col:
            self.cb_value.clear()
            return
        try:
            self._fill(self.cb_value, kpi_svc.distinct_values(self._df, col))
        except Exception:
            log.debug("could not list distinct values of %s", col, exc_info=True)
            self.cb_value.clear()

    def _on_type_changed(self, type_label: str) -> None:
        """Handle the type changed event."""
        fields = kpi_svc.kpi_spec(type_label)["fields"]
        for name, pool in (("col", self._num), ("col_any", self._any),
                           ("col_date", self._dates)):
            if name in fields:
                self._fill(self.cb_col, pool or self._any)
                break
        self._fill(self.cb_group, self._cat or self._any)
        self._fill(self.cb_metric, self._num)
        self._fill(self.cb_date, self._dates)

        wants_col = bool({"col", "col_any", "col_date"} & set(fields))
        self.rows["col"].setVisible(wants_col)
        for name, row in self.rows.items():
            if name == "col":
                continue
            row.setVisible(name in fields)
        if "group_col" in fields:
            self._reload_values()
        self._restore_recipe()
        self._refresh()

    def _restore_recipe(self) -> None:
        """Restore recipe."""
        r = self._recipe
        if not r:
            return
        for combo, key in ((self.cb_col, "col"), (self.cb_group, "group_col"),
                           (self.cb_metric, "metric_col"),
                           (self.cb_date, "filter_col")):
            want = str(r.get(key) or "")
            if want and want in [combo.itemText(i) for i in range(combo.count())]:
                combo.blockSignals(True)
                combo.setCurrentText(want)
                combo.blockSignals(False)
        if "group_col" in kpi_svc.kpi_spec(self.cb_type.currentText())["fields"]:
            self._reload_values()
        if r.get("filter_val") is not None:
            self.cb_value.blockSignals(True)
            self.cb_value.setCurrentText(str(r["filter_val"]))
            self.cb_value.blockSignals(False)
        if r.get("metric_id"):
            idx_m = self.cb_semantic_metric.findData(str(r["metric_id"]))
            if idx_m >= 0:
                self.cb_semantic_metric.blockSignals(True)
                self.cb_semantic_metric.setCurrentIndex(idx_m)
                self.cb_semantic_metric.blockSignals(False)
        for le, key in ((self.le_formula, "formula"),
                        (self.le_period, "baseline_period")):
            if r.get(key):
                le.blockSignals(True)
                le.setText(str(r[key]))
                le.blockSignals(False)
        saved_label = str(r.get("label") or "").strip()
        if not saved_label and "label" not in r:
            saved_label = str(self._existing.get("label") or "").strip()
        if saved_label and not self.le_label.text().strip():
            self.le_label.blockSignals(True)
            self.le_label.setText(saved_label)
            self.le_label.blockSignals(False)

    def _current_args(self) -> dict:
        """Perform current args."""
        def _text(w: QWidget) -> Optional[str]:
            v = w.text().strip() if isinstance(w, QLineEdit) else w.currentText().strip()
            return v or None

        args = {
            "col": _text(self.cb_col),
            "group_col": _text(self.cb_group),
            "metric_col": _text(self.cb_metric),
            "filter_col": _text(self.cb_date),
            "filter_val": _text(self.cb_value),
            "metric_id": str(self.cb_semantic_metric.currentData() or ""),
            "formula": self.le_formula.text().strip(),
            "baseline_period": self.le_period.text().strip(),
            "label": _text(self.le_label),
            "data_model": self._data_model,
            "semantic_catalog": self._semantic_catalog,
        }
        if self._sparkline_dirty:
            sp = self._collect_sparkline_dict()
            if sp.get("date_col"):
                args["trend_date_col"] = sp["date_col"]
            if sp.get("granularity") and sp["granularity"] != "auto":
                args["trend_granularity"] = sp["granularity"]
            if sp.get("invert_polarity"):
                args["invert_polarity"] = True
            args["sparkline"] = sp
        return args

    def _on_label_changed(self, needs_recalc: bool = False) -> None:
        """Rename the card without recomputing it.

        The label is not an input to ``calc_kpi``: it is echoed into the result
        and painted. Recomputing for it meant a typed title blanked the preview
        to "Calculating…" and disabled Update -- a whole aggregation and trend
        walk per keystroke, for a string that changes no number. The label is
        patched into the LAST result instead, and only the preview is re-painted.
        """
        if needs_recalc:
            self._refresh()
            return
        if self._last_preview and self._last_preview[1]:
            revision, kpi = self._last_preview
            fresh = dict(kpi)
            typed = self.le_label.text().strip()
            fresh["label"] = typed or str(kpi.get("label") or "")
            rec = dict(fresh.get("_recipe") or {})
            rec["label"] = typed or None
            fresh["_recipe"] = rec
            self._last_preview = (revision, fresh)
            self._ok_button.setEnabled(
                not str(fresh.get("value", "")).startswith("Err:"))
            self._paint_preview(fresh)

    def _refresh(self) -> None:
        """Refresh the widget."""
        self._preview_revision += 1
        self._pending_preview = (
            self._preview_revision, self.cb_type.currentText(),
            self._current_args())
        self._last_preview = None
        self._ok_button.setEnabled(False)
        self.lbl_preview_value.setText("Calculating…")
        self._preview_timer.start()

    def _start_preview(self) -> None:
        """Start preview."""
        if self._preview_active or self._pending_preview is None:
            return
        revision, kpi_type, args = self._pending_preview
        self._pending_preview = None
        self._preview_active = True
        task = _KpiPreviewTask(revision, self._calculation_data, kpi_type, args)
        task.signals.ready.connect(self._on_preview_ready)
        self._preview_task = task
        # NOT QThreadPool.globalInstance(). The global pool is shared with the
        # report writer and with PayloadColumnsWorker, so while a board rebuild
        # is in flight -- which is exactly when a KPI is being edited -- the
        # preview queued behind a multi-second document build and the card sat
        # on "Calculating…" for the whole of it. The calculation itself mea-
        # sures ~11ms on 500k rows; the wait was the queue, not the maths.
        self._preview_pool.start(task)

    def _on_preview_ready(self, revision: int, kpi: dict) -> None:
        """Handle the preview ready event."""
        self._preview_active = False
        self._preview_task = None
        if revision == self._preview_revision:
            self._last_preview = (revision, kpi)
            bad = str(kpi.get("value", "")).startswith("Err:")
            self._ok_button.setEnabled(not bad)
            self._paint_preview(kpi)
        if self._pending_preview is not None:
            self._preview_timer.start(0)

    def _paint_preview_from_last(self) -> None:
        """Paint preview from last."""
        if self._last_preview and self._last_preview[1]:
            self._paint_preview(self._last_preview[1])

    def _paint_preview(self, kpi: dict) -> None:
        """Paint preview."""
        bad = str(kpi.get("value", "")).startswith("Err:")
        if bad:
            # Route the engine's message to the friendly notice and stop:
            # there is no value, trend or delta to paint, and painting them
            # anyway is what put "Err: Pick a column" in the 28px headline.
            self._show_preview_error(str(kpi.get("value", "")))
            return
        self._hide_preview_error()
        ov = self._style_override
        sp = self._collect_sparkline_dict()

        # Box styling
        box_css = []
        if ov.get("card_bg"):
            box_css.append(f"background: {ov['card_bg']};")
        if ov.get("border_color"):
            box_css.append(f"border: 1px solid {ov['border_color']};")
        if ov.get("border_radius") not in (None, ""):
            box_css.append(f"border-radius: {int(ov['border_radius'])}px;")
        self._preview_box.setStyleSheet(
            f"#kpi_preview {{{' '.join(box_css)}}}" if box_css else "")

        align_map = {
            "left": Qt.AlignLeft | Qt.AlignVCenter,
            "center": Qt.AlignCenter,
            "right": Qt.AlignRight | Qt.AlignVCenter,
        }
        val_align = align_map.get(str(ov.get("val_align") or "center"), Qt.AlignCenter)
        lbl_align = align_map.get(str(ov.get("label_align") or "center"), Qt.AlignCenter)
        self.lbl_preview_value.setAlignment(val_align)
        self.lbl_preview_delta.setAlignment(val_align)
        self.lbl_preview_spark.setAlignment(val_align)
        self.lbl_preview_label.setAlignment(lbl_align)

        lbl_txt = str(kpi.get("label", ""))
        if ov.get("label_upper") is True:
            lbl_txt = lbl_txt.upper()
        self.lbl_preview_label.setText(lbl_txt)
        lbl_sz = int(ov.get("label_size") or 12)
        lbl_col = f"color: {ov['label_color']};" if ov.get("label_color") else "color: palette(dark);"
        font_css = ""
        if ov.get("font_family"):
            # The preview has to show the chosen typeface, or the picker looks
            # like it did nothing until the card is committed.
            font_css = f'font-family: "{str(ov["font_family"]).replace(chr(34), "")}";'
        self.lbl_preview_label.setStyleSheet(
            f"font-size: {lbl_sz}px; {font_css} {lbl_col}")

        full_val = f"{kpi.get('prefix', '')}{kpi.get('value', '--')}{kpi.get('suffix', '')}"
        # Same shortening the card and the export will apply, so the preview
        # is not a third rendering of the number.
        try:
            from modules.kpi_units import format_value as _fmt
        except Exception:                      # pragma: no cover - import shim
            _fmt = lambda v, u, p, s: (f"{p}{v}{s}", f"{p}{v}{s}")  # noqa: E731
        shown_val, exact_val = _fmt(str(kpi.get("value", "--")),
                                    str(ov.get("unit") or "auto"),
                                    str(kpi.get("prefix", "")),
                                    str(kpi.get("suffix", "")))
        self.lbl_preview_value.setText(shown_val)
        self.lbl_preview_value.setToolTip(
            f"Exact value: {exact_val}" if shown_val != exact_val else "")
        val_sz = int(ov.get("val_size") or 28)
        val_col = "#ef4444" if bad else str(ov.get("value_color") or "")
        val_col_css = f"color: {val_col};" if val_col else ""
        self.lbl_preview_value.setStyleSheet(
            f"font-size: {val_sz}px; font-weight: 700; {font_css} {val_col_css}")

        # Determine effective negative/positive polarity (Smart Auto + Invert)
        raw_val_str = str(kpi.get("value", "")).strip()
        head_neg = raw_val_str.startswith("-") or raw_val_str.startswith("\u2212")
        chg = kpi.get("trend_change_pct")
        try:
            raw_down = (kpi.get("trend_direction") == "down") or (chg is not None and float(chg) < 0) or head_neg
        except (TypeError, ValueError):
            raw_down = head_neg
        invert_pol = bool(sp.get("invert_polarity")) or sp.get("color_mode") == "invert"
        eff_down = (not raw_down) if (invert_pol and (chg is not None or head_neg)) else raw_down

        if sp.get("color_mode") == "custom" and sp.get("line_color"):
            stroke_hex = str(sp["line_color"])
        else:
            stroke_hex = "#ef4444" if eff_down else "#22c55e"

        # Delta text
        delta_txt = str(kpi.get("delta") or "")
        if not sp.get("show_delta", True) or not delta_txt:
            self.lbl_preview_delta.setVisible(False)
        else:
            self.lbl_preview_delta.setVisible(True)
            self.lbl_preview_delta.setText(delta_txt)
            dcol = "#f87171" if eff_down else "#34d399"
            self.lbl_preview_delta.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {dcol};")

        # Sparkline pixmap
        trend = kpi.get("trend") or []
        if not sp.get("enabled", True) or len(trend) < 2:
            self.lbl_preview_spark.setVisible(False)
            return
        self.lbl_preview_spark.setVisible(True)
        dpr = max(1.0, self.devicePixelRatioF())
        # The label's REAL width, with no upper cap: a capped pixmap is centred
        # in an uncapped label, which puts the dead band straight back. Only a
        # zero width (before the dialog is laid out) falls back to a sensible
        # minimum.
        w_px = int(max(120, self.lbl_preview_spark.width()))
        h_px = 32
        pm = QPixmap(int(w_px * dpr), int(h_px * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing, True)
        try:
            vals = [float(p[1]) for p in trend]
            lo, hi = min(vals), max(vals)
            span = (hi - lo) or 1.0
            pts = [
                QPointF(6.0 + i * (w_px - 12.0) / (len(vals) - 1),
                        27.0 - (v - lo) * 21.0 / span)
                for i, v in enumerate(vals)
            ]
            qcol = QColor(stroke_hex)
            stype = sp.get("type", "line")
            lw = float(sp.get("line_width") or 2.3)

            if stype == "column":
                bw = max(2.5, min(12.0, (w_px - 12.0) / len(vals) * 0.68))
                fill_c = QColor(qcol)
                fill_c.setAlphaF(0.85)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(fill_c))
                for p in pts:
                    bh = max(2.0, 29.0 - p.y())
                    painter.drawRoundedRect(QRectF(p.x() - bw / 2.0, 29.0 - bh, bw, bh), 1.5, 1.5)
            else:
                path = QPainterPath(pts[0])
                if sp.get("smooth", True) and len(pts) > 2:
                    for i in range(len(pts) - 1):
                        p0 = pts[i - 1] if i > 0 else pts[i]
                        p1 = pts[i]
                        p2 = pts[i + 1]
                        p3 = pts[i + 2] if i + 2 < len(pts) else p2
                        c1 = QPointF(p1.x() + (p2.x() - p0.x()) / 6.0,
                                     max(2.0, min(30.0, p1.y() + (p2.y() - p0.y()) / 6.0)))
                        c2 = QPointF(p2.x() - (p3.x() - p1.x()) / 6.0,
                                     max(2.0, min(30.0, p2.y() - (p3.y() - p1.y()) / 6.0)))
                        path.cubicTo(c1, c2, p2)
                else:
                    for p in pts[1:]:
                        path.lineTo(p)

                if stype == "area":
                    area = QPainterPath(path)
                    area.lineTo(QPointF(pts[-1].x(), 30.0))
                    area.lineTo(QPointF(pts[0].x(), 30.0))
                    area.closeSubpath()
                    grad = QLinearGradient(0, 2, 0, 30)
                    c_top = QColor(qcol)
                    c_top.setAlphaF(0.35)
                    c_bot = QColor(qcol)
                    c_bot.setAlphaF(0.02)
                    grad.setColorAt(0.0, c_top)
                    grad.setColorAt(1.0, c_bot)
                    painter.fillPath(area, QBrush(grad))

                pen = QPen(qcol, lw, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(path)

            # Markers
            hi_idx = vals.index(hi)
            lo_idx = vals.index(lo)
            if sp.get("marker_high"):
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(QColor("#22c55e")))
                painter.drawEllipse(pts[hi_idx], 2.8, 2.8)
            if sp.get("marker_low"):
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(QColor("#ef4444")))
                painter.drawEllipse(pts[lo_idx], 2.8, 2.8)
            if sp.get("marker_last", True):
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(qcol))
                painter.drawEllipse(pts[-1], 2.6, 2.6)
        finally:
            painter.end()
        self.lbl_preview_spark.setPixmap(pm)

    def result_kpi(self) -> dict:
        """The finished card, ready to store. Includes ``uid`` and ``_recipe``."""
        if self._last_preview and self._last_preview[0] == self._preview_revision:
            out = dict(self._last_preview[1])
        else:
            out = kpi_svc.calc_kpi(self._calculation_data,
                                   self.cb_type.currentText(),
                                   **self._current_args())
        out["uid"] = self._uid
        typed_label = self.le_label.text().strip()
        if typed_label:
            out["label"] = typed_label
        rec = dict(out.get("_recipe") or {})
        rec["label"] = typed_label or None
        out["_recipe"] = rec

        clean_style = {
            key: value for key, value in self._style_override.items()
            if value not in (None, "")
        }
        if clean_style:
            out["style"] = clean_style
        else:
            out.pop("style", None)

        if self._sparkline_dirty:
            out["sparkline"] = self._collect_sparkline_dict()
        elif not self._sparkline_override:
            out.pop("sparkline", None)
        return out
