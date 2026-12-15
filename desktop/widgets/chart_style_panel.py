"""desktop/widgets/chart_style_panel.py -- Granular chart styling controls.

Qt UI for backend/chart_style.py's style dict. Emits style_changed(dict)
on every control change; the caller (ChartCard) re-renders the chart
from its original figure with the new style applied -- this panel
never touches Plotly figures directly, it only produces a plain dict.
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QLabel, QComboBox, QCheckBox,
    QSpinBox, QDoubleSpinBox, QPushButton, QColorDialog, QGroupBox,
)

from chart_style import default_style, FONT_FAMILIES, MARKER_CHART_TYPES, VALUE_LABEL_CHART_TYPES
from modules.charts import PALETTES


class ChartStylePanel(QWidget):
    """Granular chart styling controls -- palette, legend, gridlines,
    bar gap, value labels, font, marker size/opacity. Shows/hides
    controls that don't apply to the given chart_type, same intent as
    the old codebase's has_control()/get_chart_type_capabilities()."""

    style_changed = Signal(dict)

    def __init__(self, chart_type: str = "", style: Optional[dict] = None, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._chart_type = chart_type
        self._style = {**default_style(), **(style or {})}
        self._updating = False  # guards against re-entrant signal emission while setting initial values
        self._build_ui()

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(10)


        # -- Colors --
        color_group = QGroupBox("🎨 Colors")
        color_form = QFormLayout(color_group)
        color_form.setContentsMargins(12, 14, 12, 12)

        self.palette_combo = QComboBox()
        self.palette_combo.addItems(list(PALETTES.keys()))
        try:
            from desktop.widgets.analysis_settings.base import apply_palette_swatches
            apply_palette_swatches(self.palette_combo, PALETTES)
        except Exception:
            pass
        self.palette_combo.setCurrentText(self._style["palette"])
        self.palette_combo.currentTextChanged.connect(lambda v: self._on_field("palette", v))
        color_form.addRow(self._label("Palette"), self.palette_combo)
        root.addWidget(color_group)

        # -- Layout --
        layout_group = QGroupBox("📐 Layout")
        layout_form = QFormLayout(layout_group)
        layout_form.setContentsMargins(12, 14, 12, 12)

        self.legend_check = QCheckBox("Show legend")
        self.legend_check.setChecked(self._style["show_legend"])
        self.legend_check.setStyleSheet("font-size: 12px;")
        self.legend_check.toggled.connect(lambda v: self._on_field("show_legend", v))
        layout_form.addRow(self.legend_check)

        self.gridlines_check = QCheckBox("Show gridlines")
        self.gridlines_check.setChecked(self._style["show_gridlines"])
        self.gridlines_check.setStyleSheet("font-size: 12px;")
        self.gridlines_check.toggled.connect(lambda v: self._on_field("show_gridlines", v))
        layout_form.addRow(self.gridlines_check)

        self.bargap_spin = QDoubleSpinBox()
        self.bargap_spin.setRange(0.0, 0.9)
        self.bargap_spin.setSingleStep(0.05)
        self.bargap_spin.setValue(self._style["bar_gap"])
        self.bargap_spin.valueChanged.connect(lambda v: self._on_field("bar_gap", v))
        layout_form.addRow(self._label("Bar gap"), self.bargap_spin)
        root.addWidget(layout_group)

        # -- Value labels --
        label_group = QGroupBox("🔢 Value Labels")
        label_form = QFormLayout(label_group)
        label_form.setContentsMargins(12, 14, 12, 12)

        self.value_labels_check = QCheckBox("Show value labels")
        self.value_labels_check.setChecked(self._style["show_value_labels"])
        self.value_labels_check.setStyleSheet("font-size: 12px;")
        self.value_labels_check.toggled.connect(lambda v: self._on_field("show_value_labels", v))
        label_form.addRow(self.value_labels_check)

        self.label_color_btn = self._make_color_field("value_label_color")
        label_form.addRow(self._label("Label color"), self.label_color_btn)
        root.addWidget(label_group)
        label_group.setVisible(not self._chart_type or self._chart_type in VALUE_LABEL_CHART_TYPES)

        # -- Typography --
        font_group = QGroupBox("🔤 Typography")
        font_form = QFormLayout(font_group)
        font_form.setContentsMargins(12, 14, 12, 12)

        self.font_combo = QComboBox()
        self.font_combo.addItems(FONT_FAMILIES)
        self.font_combo.setCurrentText(self._style["font_family"])
        self.font_combo.currentTextChanged.connect(lambda v: self._on_field("font_family", v))
        font_form.addRow(self._label("Font"), self.font_combo)

        self.font_size_spin = QSpinBox()
        self.font_size_spin.setRange(8, 32)
        self.font_size_spin.setValue(self._style["font_size"])
        self.font_size_spin.valueChanged.connect(lambda v: self._on_field("font_size", v))
        font_form.addRow(self._label("Body size"), self.font_size_spin)

        self.title_size_spin = QSpinBox()
        self.title_size_spin.setRange(10, 48)
        self.title_size_spin.setValue(self._style["title_font_size"])
        self.title_size_spin.valueChanged.connect(lambda v: self._on_field("title_font_size", v))
        font_form.addRow(self._label("Title size"), self.title_size_spin)
        root.addWidget(font_group)

        # -- Markers (scatter/map only) --
        self.marker_group = QGroupBox("⚫ Markers")
        marker_form = QFormLayout(self.marker_group)
        marker_form.setContentsMargins(12, 14, 12, 12)

        self.marker_size_spin = QSpinBox()
        self.marker_size_spin.setRange(2, 30)
        self.marker_size_spin.setValue(self._style["marker_size"])
        self.marker_size_spin.valueChanged.connect(lambda v: self._on_field("marker_size", v))
        marker_form.addRow(self._label("Size"), self.marker_size_spin)

        self.marker_opacity_spin = QDoubleSpinBox()
        self.marker_opacity_spin.setRange(0.1, 1.0)
        self.marker_opacity_spin.setSingleStep(0.05)
        self.marker_opacity_spin.setValue(self._style["marker_opacity"])
        self.marker_opacity_spin.valueChanged.connect(lambda v: self._on_field("marker_opacity", v))
        marker_form.addRow(self._label("Opacity"), self.marker_opacity_spin)
        root.addWidget(self.marker_group)
        self.marker_group.setVisible(not self._chart_type or self._chart_type in MARKER_CHART_TYPES)

        root.addStretch()

    def _make_color_field(self, key: str) -> QPushButton:
        """Build color field."""
        default = self._style.get(key, "#ffffff")
        swatch = QPushButton()
        swatch.setFixedSize(32, 22)
        swatch.setCursor(Qt.PointingHandCursor)
        swatch.setStyleSheet(f"background:{default}; border:1px solid palette(mid); border-radius:4px;")

        def pick():
            color = QColorDialog.getColor(QColor(self._style.get(key, default)), self)
            if color.isValid():
                hexval = color.name()
                swatch.setStyleSheet(f"background:{hexval}; border:1px solid palette(mid); border-radius:4px;")
                self._on_field(key, hexval)

        swatch.clicked.connect(pick)
        return swatch

    @staticmethod
    def _label(text: str) -> QLabel:
        """Label the widget."""
        lbl = QLabel(text)
        lbl.setProperty("class", "faint")
        lbl.setStyleSheet("font-size: 12px;")
        return lbl

    def _on_field(self, key: str, value) -> None:
        """Handle the field event."""
        if self._updating:
            return
        self._style[key] = value
        self.style_changed.emit(dict(self._style))

    def current_style(self) -> dict:
        """Perform current style."""
        return dict(self._style)


class NoteStylePanel(QWidget):
    """Per-chart NOTE styling: background, transparency, ink, font.

    Notes styling used to be a single board-wide pass over every ``.notes``
    node, so changing one chart's note restyled all of them. This panel edits
    ONE chart's note, and it is applied by uid AFTER the global pass, so the
    two can differ. The transparency mode is the requested "background colour
    mode & transparent background": with it on, the note paints nothing behind
    the text and the card/canvas shows through.
    """

    note_style_changed = Signal(dict)

    BACKGROUND_MODES = ("Inherit board", "Custom colour", "Transparent")
    _MODE_KEYS = ("inherit", "custom", "none")

    def __init__(self, style: Optional[dict] = None, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._style = dict(style or {})
        self._updating = False
        self._build_ui()

    def _build_ui(self) -> None:
        """Build ui."""
        from PySide6.QtWidgets import (QComboBox, QFormLayout, QGroupBox,
                                       QLineEdit, QPushButton, QSpinBox,
                                       QVBoxLayout)

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(8)

        box = QGroupBox("This chart's note")
        form = QFormLayout(box)

        self.cb_mode = QComboBox()
        self.cb_mode.addItems(list(self.BACKGROUND_MODES))
        current = str(self._style.get("background_mode") or "inherit").lower()
        mode_index = (self._MODE_KEYS.index(current)
                      if current in self._MODE_KEYS else 0)
        self.cb_mode.setCurrentIndex(mode_index)
        self.cb_mode.setToolTip(
            "Inherit board = use the Notes Typography colours. "
            "Custom = pick this note's own colours. "
            "Transparent = no background or border; the card shows through.")
        form.addRow("Background", self.cb_mode)

        self.ed_bg = QLineEdit(str(self._style.get("bg") or ""))
        self.ed_bg.setPlaceholderText("#fffbeb (blank = inherit)")
        form.addRow("Note background", self.ed_bg)

        self.ed_border = QLineEdit(str(self._style.get("border") or ""))
        self.ed_border.setPlaceholderText("#f59e0b (blank = inherit)")
        form.addRow("Note border", self.ed_border)

        self.ed_color = QLineEdit(str(self._style.get("color") or ""))
        self.ed_color.setPlaceholderText("#0f172a (blank = inherit)")
        form.addRow("Text colour", self.ed_color)

        self.sp_size = QSpinBox()
        self.sp_size.setRange(0, 72)
        self.sp_size.setSpecialValueText("Inherit")
        self.sp_size.setValue(int(self._style.get("size") or 0))
        form.addRow("Text size", self.sp_size)

        self.btn_clear = QPushButton("Reset this note")
        form.addRow("", self.btn_clear)

        root.addWidget(box)
        root.addStretch(1)

        self.cb_mode.currentIndexChanged.connect(self._on_mode)
        for widget in (self.ed_bg, self.ed_border, self.ed_color):
            widget.textChanged.connect(self._emit)
        self.sp_size.valueChanged.connect(self._emit)
        self.btn_clear.clicked.connect(self._on_clear)
        self._sync_enabled()
        self._emit()

    # -- behaviour ---------------------------------------------------------
    def _mode(self) -> str:
        """Perform mode."""
        index = self.cb_mode.currentIndex()
        return self._MODE_KEYS[index] if 0 <= index < len(self._MODE_KEYS) else "inherit"

    def _sync_enabled(self) -> None:
        """Synchronize enabled."""
        custom = self._mode() == "custom"
        self.ed_bg.setEnabled(custom)
        self.ed_border.setEnabled(custom)

    def _on_mode(self, *_args) -> None:
        """Handle the mode event."""
        self._sync_enabled()
        self._emit()

    def _on_clear(self) -> None:
        """Handle the clear event."""
        self._updating = True
        try:
            self.cb_mode.setCurrentIndex(0)
            for widget in (self.ed_bg, self.ed_border, self.ed_color):
                widget.setText("")
            self.sp_size.setValue(0)
        finally:
            self._updating = False
        self._sync_enabled()
        self._emit()

    def payload(self) -> dict:
        """The override dict the exporter reads for this chart."""
        mode = self._mode()
        data = {"background_mode": mode}
        if mode == "custom":
            if self.ed_bg.text().strip():
                data["bg"] = self.ed_bg.text().strip()
            if self.ed_border.text().strip():
                data["border"] = self.ed_border.text().strip()
        if self.ed_color.text().strip():
            data["color"] = self.ed_color.text().strip()
        if self.sp_size.value() > 0:
            data["size"] = int(self.sp_size.value())
        return data

    def _emit(self, *_args) -> None:
        """Emit the widget."""
        if getattr(self, "_updating", False):
            return
        self.note_style_changed.emit(self.payload())
