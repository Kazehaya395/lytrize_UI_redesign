"""desktop/widgets/slicer_dialog.py -- The "Add / Edit Slicer" form.

Clean, modern 2-tab slicer configuration ("Filter & Scope" + "Card Appearance")
with immediate conditional row visibility and isolated per-slicer styling.

Design invariants:
* ``Chart`` row is shown ONLY when ``Affects`` is ``One chart`` (and charts exist).
* ``Charts`` multi-select list is shown ONLY when ``Affects`` is ``Multiple charts`` (and charts exist).
* ``Top N`` and ``Keep`` rows are shown ONLY when ``Control`` is ``top_n``.
* Per-card ``style`` overrides apply exclusively to this slicer card; untouched
  settings stay omitted so the card inherits the board theme cleanly.
"""

from __future__ import annotations
from desktop.widgets import block_signals

import base64
import logging
import mimetypes
from pathlib import Path
from typing import Optional

import pandas as pd
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QColorDialog, QDialog, QDialogButtonBox, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QSlider, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from services import slicer_service as slicer_svc
from services.filter_service import distinct_values, filterable_columns, numeric_bounds

log = logging.getLogger(__name__)

_ALLOWED_SLICER_STYLE_KEYS = (
    "label_color", "value_color", "card_bg", "border_color",
    "label_size", "value_size", "border_radius",
    "label_font", "label_font_style", "label_align",
    "value_font", "value_font_style",
    "list_orientation", "bg_image", "bg_image_opacity",
)

_FONT_STYLES = (
    ("Auto", ""),
    ("Regular", "regular"),
    ("Bold", "bold"),
    ("Italic", "italic"),
    ("Bold Italic", "bold_italic"),
)

_ALIGN_CHOICES = (
    ("Auto", ""),
    ("Left", "left"),
    ("Center", "center"),
    ("Right", "right"),
)


def _encode_image_file(path: str | Path) -> str:
    """Encode image file."""
    p = Path(path).expanduser().resolve()
    raw = p.read_bytes()
    mime, _ = mimetypes.guess_type(str(p))
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _field_row(label: str, widget: QWidget, tip: str = "", label_w: int = 100) -> QWidget:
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


class SlicerDialog(QDialog):
    """Build or edit one slicer against the current dataset."""

    def __init__(self, df: pd.DataFrame, parent=None, charts=None,
                 existing: Optional[dict] = None, *,
                 recipes: Optional[dict] = None,
                 preset_scope: Optional[str] = None,
                 preset_target: Optional[str] = None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.setWindowTitle("Edit Slicer" if existing else "Add Slicer")
        self.setMinimumWidth(560)
        self._df = df
        self._existing = dict(existing or {})
        self._charts = list(charts or [])
        self._recipes = dict(recipes or {})
        self._preset_scope = preset_scope
        self._preset_target = preset_target
        self._columns = filterable_columns(df)

        raw_style = self._existing.get("style")
        self._style_override: dict = {}
        if isinstance(raw_style, dict):
            for key, value in raw_style.items():
                if key in _ALLOWED_SLICER_STYLE_KEYS and value not in (None, ""):
                    self._style_override[key] = value
        self._style_buttons: dict[str, QPushButton] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("slicer_dialog_tabs")
        self.tabs.addTab(self._build_filter_tab(), "Filter && Scope")
        self.tabs.addTab(self._build_appearance_tab(), "Card Appearance")
        root.addWidget(self.tabs)

        root.addWidget(self._build_preview())

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok = buttons.button(QDialogButtonBox.Ok)
        ok.setText("Update Slicer" if existing else "Add Slicer")
        ok.setProperty("kind", "primary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._sync_style_controls_from_override()
        self._wire()
        self._on_column_changed(self.cb_column.currentText())
        self._load_existing()
        self._apply_presets()
        self._sync_row_visibility()

    # -- Tab builders -----------------------------------------------------

    def _build_filter_tab(self) -> QWidget:
        """Build filter tab."""
        page = QWidget()
        page.setObjectName("slicer_tab_filter")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)

        self.cb_column = QComboBox()
        self.cb_column.addItems(self._columns)
        self.cb_column.setToolTip(
            "The column this slicer filters on.\n"
            "Other slicers dynamically narrow to matching values when active.")
        lay.addWidget(_field_row("Column", self.cb_column))

        self.cb_widget = QComboBox()
        self.cb_widget.setToolTip(
            "How the value is picked. Only controls valid for the chosen\n"
            "column type are offered (list, dropdown, search, slider, top_n).")
        lay.addWidget(_field_row("Control", self.cb_widget))

        self.cb_scope = QComboBox()
        scope_items = ["Whole report"]
        if self._charts or str(self._existing.get("scope")) in ("chart", "charts"):
            scope_items.extend(["One chart", "Multiple charts"])
        self.cb_scope.addItems(scope_items)
        self.cb_scope.setToolTip(
            "\"Whole report\" filters every chart, KPI, and cascading slicer.\n"
            "\"One chart\" filters only the single chart chosen below.\n"
            "\"Multiple charts\" filters only the checked charts below.")
        lay.addWidget(_field_row("Affects", self.cb_scope))

        self.cb_target = QComboBox()
        self.cb_target.addItem("", "")
        for uid, title, _fig in self._charts:
            self.cb_target.addItem(str(title or uid), str(uid))
        self._row_target = _field_row(
            "Chart", self.cb_target,
            "Only this chart is filtered; the rest of the board is untouched.")
        lay.addWidget(self._row_target)

        targets_wrap = QWidget()
        targets_lay = QVBoxLayout(targets_wrap)
        targets_lay.setContentsMargins(0, 0, 0, 0)
        targets_lay.setSpacing(4)
        targets_bar = QHBoxLayout()
        targets_bar.setContentsMargins(0, 0, 0, 0)
        targets_bar.setSpacing(6)
        self.lbl_targets_count = QLabel("0 selected")
        self.lbl_targets_count.setStyleSheet("font-size: 11px; color: palette(dark);")
        self.btn_targets_all = QPushButton("Select all")
        self.btn_targets_all.setCursor(Qt.PointingHandCursor)
        self.btn_targets_all.setStyleSheet("padding: 2px 8px; font-size: 11px;")
        self.btn_targets_clear = QPushButton("Clear")
        self.btn_targets_clear.setCursor(Qt.PointingHandCursor)
        self.btn_targets_clear.setStyleSheet("padding: 2px 8px; font-size: 11px;")
        targets_bar.addWidget(self.lbl_targets_count)
        targets_bar.addStretch(1)
        targets_bar.addWidget(self.btn_targets_all)
        targets_bar.addWidget(self.btn_targets_clear)
        targets_lay.addLayout(targets_bar)

        self.lw_targets = QListWidget()
        self.lw_targets.setSelectionMode(QListWidget.NoSelection)
        self.lw_targets.setMinimumHeight(110)
        self.lw_targets.setMaximumHeight(165)
        for uid, title, _fig in self._charts:
            item = QListWidgetItem(str(title or uid))
            item.setData(Qt.UserRole, str(uid))
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            self.lw_targets.addItem(item)
        targets_lay.addWidget(self.lw_targets)
        self._row_targets = _field_row(
            "Charts", targets_wrap,
            "Only the checked charts are filtered; the rest of the board is untouched.")
        lay.addWidget(self._row_targets)

        self.cb_topn = QSpinBox()
        self.cb_topn.setRange(1, 1000)
        self.cb_topn.setValue(10)
        self._row_topn = _field_row(
            "Top N", self.cb_topn,
            "How many of the largest (or smallest) members to keep.")
        lay.addWidget(self._row_topn)

        self.cb_least = QComboBox()
        self.cb_least.addItems(["Largest", "Smallest"])
        self._row_least = _field_row("Keep", self.cb_least)
        lay.addWidget(self._row_least)

        self.le_label = QLineEdit()
        self.le_label.setPlaceholderText("Leave blank to use the column name")
        lay.addWidget(_field_row("Card title", self.le_label,
                                 "The heading shown on the slicer card."))

        self.chk_exclude_kpis = QCheckBox("Keep KPI cards excluded from this filter")
        self.chk_exclude_kpis.setToolTip(
            "When checked, this slicer still filters charts and cascading slicers, "
            "while leaving KPI card values unfiltered.")
        self._row_exclude_kpis = _field_row("KPI cards", self.chk_exclude_kpis)
        lay.addWidget(self._row_exclude_kpis)

        self.lbl_affected = QLabel("")
        self.lbl_affected.setWordWrap(True)
        self.lbl_affected.setStyleSheet("font-size: 11px; color: palette(dark);")
        lay.addWidget(self.lbl_affected)

        lay.addStretch(1)
        return page

    def _build_appearance_tab(self) -> QWidget:
        """Build appearance tab."""
        style_box = QFrame()
        style_box.setObjectName("slicer_style_override")
        style_lay = QVBoxLayout(style_box)
        style_lay.setContentsMargins(14, 14, 14, 14)
        style_lay.setSpacing(10)

        style_hint = QLabel(
            "Appearance overrides apply to THIS slicer card only and never "
            "affect other slicers on the canvas. Leave controls on Auto to "
            "inherit the board theme.")
        style_hint.setWordWrap(True)
        style_hint.setStyleSheet("font-size: 11px; color: palette(dark);")
        style_lay.addWidget(style_hint)

        sw_widget = QWidget()
        style_row = QHBoxLayout(sw_widget)
        style_row.setContentsMargins(0, 0, 0, 0)
        style_row.setSpacing(10)
        for key, text in (
            ("label_color", "Label"),
            ("value_color", "Values"),
            ("card_bg", "Card BG"),
            ("border_color", "Border"),
        ):
            style_row.addWidget(self._make_swatch(key, text))
        style_row.addStretch()
        btn_reset_style = QPushButton("Reset Appearance")
        btn_reset_style.setToolTip(
            "Clear all appearance overrides on this slicer and follow the board theme.")
        btn_reset_style.clicked.connect(self._reset_style_override)
        style_row.addWidget(btn_reset_style)
        style_lay.addWidget(_field_row("Colours", sw_widget))

        typo_widget = QWidget()
        typo_lay = QHBoxLayout(typo_widget)
        typo_lay.setContentsMargins(0, 0, 0, 0)
        typo_lay.setSpacing(8)
        self.sp_label_size = QSpinBox()
        self.sp_label_size.setRange(6, 36)
        self.sp_label_size.setSpecialValueText("Auto")
        self.sp_label_size.setSuffix(" px")
        self.sp_label_size.setValue(6)

        self.sp_value_size = QSpinBox()
        self.sp_value_size.setRange(6, 32)
        self.sp_value_size.setSpecialValueText("Auto")
        self.sp_value_size.setSuffix(" px")
        self.sp_value_size.setValue(6)

        self.sp_radius = QSpinBox()
        self.sp_radius.setRange(-1, 36)
        self.sp_radius.setSpecialValueText("Auto")
        self.sp_radius.setSuffix(" px")
        self.sp_radius.setValue(-1)

        typo_lay.addWidget(QLabel("Title:"))
        typo_lay.addWidget(self.sp_label_size)
        typo_lay.addWidget(QLabel("Values:"))
        typo_lay.addWidget(self.sp_value_size)
        typo_lay.addWidget(QLabel("Radius:"))
        typo_lay.addWidget(self.sp_radius)
        style_lay.addWidget(_field_row("Text & Shape", typo_widget))

        try:
            from chart_display import available_fonts as _available_fonts
            _FONTS = tuple(f["family"] for f in _available_fonts(prefer=("Inter",)))
        except Exception:
            try:
                from font_bundle import bundled_families as _bundled_families
                _FONTS = tuple(_bundled_families())
            except Exception:
                _FONTS = ("Inter", "Lato", "Roboto", "Open Sans", "Arial", "Georgia",
                          "Times New Roman", "Verdana", "Courier New", "Consolas")

        def _make_font_combo() -> QComboBox:
            cb = QComboBox()
            cb.addItem("Auto (board font)", "")
            for _f in _FONTS:
                cb.addItem(_f, _f)
            return cb

        def _make_style_combo() -> QComboBox:
            cb = QComboBox()
            for lbl, val in _FONT_STYLES:
                cb.addItem(lbl, val)
            return cb

        title_font_w = QWidget()
        title_font_lay = QHBoxLayout(title_font_w)
        title_font_lay.setContentsMargins(0, 0, 0, 0)
        title_font_lay.setSpacing(6)
        self.cb_label_font = _make_font_combo()
        self.cb_label_style = _make_style_combo()
        self.cb_label_align = QComboBox()
        for lbl, val in _ALIGN_CHOICES:
            self.cb_label_align.addItem(lbl, val)
        title_font_lay.addWidget(self.cb_label_font, 2)
        title_font_lay.addWidget(self.cb_label_style, 1)
        title_font_lay.addWidget(QLabel("Align:"))
        title_font_lay.addWidget(self.cb_label_align, 1)
        style_lay.addWidget(_field_row(
            "Title font", title_font_w,
            "Font family, style, and horizontal alignment for the slicer title."))

        val_font_w = QWidget()
        val_font_lay = QHBoxLayout(val_font_w)
        val_font_lay.setContentsMargins(0, 0, 0, 0)
        val_font_lay.setSpacing(6)
        self.cb_value_font = _make_font_combo()
        self.cb_value_style = _make_style_combo()
        val_font_lay.addWidget(self.cb_value_font, 2)
        val_font_lay.addWidget(self.cb_value_style, 1)
        style_lay.addWidget(_field_row(
            "Values font", val_font_w,
            "Font family and style for the slicer values and controls."))

        self.cb_list_orientation = QComboBox()
        self.cb_list_orientation.addItem("Vertical", "vertical")
        self.cb_list_orientation.addItem("Horizontal", "horizontal")
        self._row_list_orientation = _field_row(
            "List layout", self.cb_list_orientation,
            "Arrange list slicer checkboxes vertically (stacked) or horizontally (wrapped side by side).")
        style_lay.addWidget(self._row_list_orientation)

        bg_img_widget = QWidget()
        bg_img_lay = QHBoxLayout(bg_img_widget)
        bg_img_lay.setContentsMargins(0, 0, 0, 0)
        bg_img_lay.setSpacing(8)
        self.btn_pick_bg_img = QPushButton("Choose Image...")
        self.btn_pick_bg_img.setCursor(Qt.PointingHandCursor)
        self.btn_pick_bg_img.setToolTip(
            "Select a background image that auto-stretches to fill this slicer card as you resize it.")
        self.btn_clear_bg_img = QPushButton("Clear")
        self.btn_clear_bg_img.setCursor(Qt.PointingHandCursor)
        self.lbl_bg_img_status = QLabel("None")
        self.lbl_bg_img_status.setStyleSheet("font-size: 11px; color: palette(dark);")
        bg_img_lay.addWidget(self.btn_pick_bg_img)
        bg_img_lay.addWidget(self.btn_clear_bg_img)
        bg_img_lay.addWidget(self.lbl_bg_img_status, 1)
        style_lay.addWidget(_field_row(
            "Background", bg_img_widget,
            "Optional background image for this slicer card (auto-stretches to card size)."))

        bg_op_widget = QWidget()
        bg_op_lay = QHBoxLayout(bg_op_widget)
        bg_op_lay.setContentsMargins(0, 0, 0, 0)
        bg_op_lay.setSpacing(8)
        self.sl_bg_opacity = QSlider(Qt.Horizontal)
        self.sl_bg_opacity.setRange(0, 100)
        self.sl_bg_opacity.setValue(100)
        self.lbl_bg_opacity = QLabel("100%")
        self.lbl_bg_opacity.setFixedWidth(38)
        self.lbl_bg_opacity.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bg_op_lay.addWidget(self.sl_bg_opacity, 1)
        bg_op_lay.addWidget(self.lbl_bg_opacity)
        self._row_bg_opacity = _field_row(
            "Image opacity", bg_op_widget,
            "Opacity of the slicer background image without fading the title or values.")
        style_lay.addWidget(self._row_bg_opacity)

        style_lay.addStretch(1)
        return style_box

    # -- Construction helpers ---------------------------------------------

    def _make_swatch(self, key: str, text: str) -> QWidget:
        """Build swatch."""
        wrap = QWidget()
        v = QVBoxLayout(wrap)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        btn = QPushButton()
        btn.setFixedSize(46, 24)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(f"Pick a colour for this slicer's {text.lower()}.")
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
            self._paint_preview_style()

    def _sync_style_controls_from_override(self) -> None:
        """Synchronize style controls from override."""
        ov = self._style_override
        ctrls = (
            self.sp_label_size, self.sp_value_size, self.sp_radius,
            self.cb_label_font, self.cb_label_style, self.cb_label_align,
            self.cb_value_font, self.cb_value_style,
            self.cb_list_orientation, self.sl_bg_opacity,
        )
        for w in ctrls:
            w.blockSignals(True)
        try:
            self.sp_label_size.setValue(int(ov["label_size"]) if ov.get("label_size") not in (None, "") else 6)
            self.sp_value_size.setValue(int(ov["value_size"]) if ov.get("value_size") not in (None, "") else 6)
            self.sp_radius.setValue(int(ov["border_radius"]) if ov.get("border_radius") not in (None, "") else -1)
            for cb, key in (
                (self.cb_label_font, "label_font"),
                (self.cb_label_style, "label_font_style"),
                (self.cb_label_align, "label_align"),
                (self.cb_value_font, "value_font"),
                (self.cb_value_style, "value_font_style"),
            ):
                val = str(ov.get(key) or "").strip()
                idx = cb.findData(val)
                if idx < 0 and val:
                    cb.addItem(val, val)
                    idx = cb.count() - 1
                cb.setCurrentIndex(idx if idx >= 0 else 0)
            orient = str(ov.get("list_orientation") or "vertical").strip().lower()
            idx = self.cb_list_orientation.findData(orient)
            self.cb_list_orientation.setCurrentIndex(idx if idx >= 0 else 0)
            raw_op = ov.get("bg_image_opacity")
            try:
                op_pct = max(0, min(100, int(round(float(raw_op))))) if raw_op not in (None, "") else 100
            except (TypeError, ValueError):
                op_pct = 100
            self.sl_bg_opacity.setValue(op_pct)
            self.lbl_bg_opacity.setText(f"{op_pct}%")
        finally:
            for w in ctrls:
                w.blockSignals(False)
        for key in self._style_buttons:
            self._refresh_swatch(key)
        self._refresh_bg_image_status()

    def _refresh_bg_image_status(self) -> None:
        """Refresh bg image status."""
        uri = str(self._style_override.get("bg_image") or "").strip()
        has_img = bool(uri)
        if has_img:
            kb = max(1, len(uri) // 1024)
            self.lbl_bg_img_status.setText(f"Image set ({kb} KB, auto-stretch)")
        else:
            self.lbl_bg_img_status.setText("None")
        self.btn_clear_bg_img.setEnabled(has_img)
        if hasattr(self, "sl_bg_opacity"):
            self.sl_bg_opacity.setEnabled(has_img)
            self.lbl_bg_opacity.setEnabled(has_img)

    def _on_style_combo_changed(self) -> None:
        """Handle the style combo changed event."""
        for cb, key in (
            (self.cb_label_font, "label_font"),
            (self.cb_label_style, "label_font_style"),
            (self.cb_label_align, "label_align"),
            (self.cb_value_font, "value_font"),
            (self.cb_value_style, "value_font_style"),
        ):
            val = str(cb.currentData() or "").strip()
            if val:
                self._style_override[key] = val
            else:
                self._style_override.pop(key, None)
        self._paint_preview_style()

    def _on_bg_opacity_changed(self, value: int) -> None:
        """Handle the bg opacity changed event."""
        pct = max(0, min(100, int(value)))
        self.lbl_bg_opacity.setText(f"{pct}%")
        if self._style_override.get("bg_image"):
            self._style_override["bg_image_opacity"] = pct
        else:
            self._style_override.pop("bg_image_opacity", None)
        self._paint_preview_style()

    def _on_list_orientation_changed(self) -> None:
        """Handle the list orientation changed event."""
        orient = str(self.cb_list_orientation.currentData() or "vertical").strip().lower()
        if orient == "horizontal":
            self._style_override["list_orientation"] = "horizontal"
        else:
            self._style_override.pop("list_orientation", None)
        self._paint_preview_style()

    def _pick_bg_image(self) -> None:
        """Open a picker to select bg image."""
        from desktop.widgets.image_file_dialog import pick_image_file
        fp = pick_image_file(
            self, "Choose Slicer Background Image", str(Path.home()),
            "Images (*.png *.jpg *.jpeg *.webp *.gif *.bmp *.svg);;All Files (*)",
        )
        if not fp:
            return
        try:
            self._style_override["bg_image"] = _encode_image_file(fp)
        except Exception as exc:
            QMessageBox.warning(self, "Image Error", f"Could not load image:\n{exc}")
            return
        self._refresh_bg_image_status()
        self._paint_preview_style()

    def _clear_bg_image(self) -> None:
        """Clear bg image."""
        self._style_override.pop("bg_image", None)
        self._style_override.pop("bg_image_opacity", None)
        self._refresh_bg_image_status()
        self._paint_preview_style()

    def _on_style_spin_changed(self) -> None:
        """Handle the style spin changed event."""
        def _put(k: str, val) -> None:
            if val in (None, ""):
                self._style_override.pop(k, None)
            else:
                self._style_override[k] = val

        _put("label_size", self.sp_label_size.value() if self.sp_label_size.value() > 6 else None)
        _put("value_size", self.sp_value_size.value() if self.sp_value_size.value() > 6 else None)
        _put("border_radius", self.sp_radius.value() if self.sp_radius.value() >= 0 else None)
        self._paint_preview_style()

    def _reset_style_override(self) -> None:
        """Reset style override."""
        self._style_override.clear()
        self._sync_style_controls_from_override()
        self._paint_preview_style()

    def _build_preview(self) -> QWidget:
        """Build preview."""
        box = QFrame()
        box.setObjectName("slicer_preview")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(3)
        self.lbl_preview_head = QLabel("Values this control will offer")
        self.lbl_preview_head.setStyleSheet("font-size: 11px; color: palette(dark); font-weight: 600;")
        self.lbl_preview = QLabel("--")
        self.lbl_preview.setWordWrap(True)
        self.lbl_preview.setStyleSheet("font-size: 12px;")
        lay.addWidget(self.lbl_preview_head)
        lay.addWidget(self.lbl_preview)
        self._preview_box = box
        return box

    def _paint_preview_style(self) -> None:
        """Paint preview style."""
        ov = self._style_override
        box_css = []
        if ov.get("card_bg"):
            box_css.append(f"background: {ov['card_bg']};")
        if ov.get("border_color"):
            box_css.append(f"border: 1px solid {ov['border_color']};")
        if ov.get("border_radius") not in (None, ""):
            box_css.append(f"border-radius: {int(ov['border_radius'])}px;")
        self._preview_box.setStyleSheet(
            f"#slicer_preview {{{' '.join(box_css)}}}" if box_css else "")

        lsz = int(ov.get("label_size") or 11)
        lcol = f"color: {ov['label_color']};" if ov.get("label_color") else "color: palette(dark);"
        lfont = f"font-family: '{ov['label_font']}';" if ov.get("label_font") else ""
        lst = str(ov.get("label_font_style") or "").lower()
        lweight = "font-weight: 400;" if lst in ("regular", "italic") else "font-weight: 700;"
        lital = "font-style: italic;" if "italic" in lst else "font-style: normal;"
        lalign = str(ov.get("label_align") or "").lower()
        if lalign == "center":
            self.lbl_preview_head.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
        elif lalign == "right":
            self.lbl_preview_head.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        else:
            self.lbl_preview_head.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.lbl_preview_head.setStyleSheet(
            f"font-size: {lsz}px; {lweight} {lital} {lfont} {lcol}")

        vsz = int(ov.get("value_size") or 12)
        vcol = f"color: {ov['value_color']};" if ov.get("value_color") else ""
        vfont = f"font-family: '{ov['value_font']}';" if ov.get("value_font") else ""
        vst = str(ov.get("value_font_style") or "").lower()
        vweight = "font-weight: 700;" if "bold" in vst else ("font-weight: 400;" if vst else "")
        vital = "font-style: italic;" if "italic" in vst else ("font-style: normal;" if vst else "")
        self.lbl_preview.setStyleSheet(
            f"font-size: {vsz}px; {vweight} {vital} {vfont} {vcol}")

    def _wire(self) -> None:
        """Connect UI signals for the widget."""
        self.cb_column.currentTextChanged.connect(self._on_column_changed)
        self.cb_widget.currentTextChanged.connect(self._on_widget_changed)
        self.cb_scope.currentTextChanged.connect(self._on_scope_changed)
        self.cb_target.currentIndexChanged.connect(
            lambda _i: self._update_affected())
        self.lw_targets.itemChanged.connect(
            lambda _item: self._on_targets_changed())
        self.btn_targets_all.clicked.connect(lambda: self._set_all_targets(True))
        self.btn_targets_clear.clicked.connect(lambda: self._set_all_targets(False))
        self.cb_topn.valueChanged.connect(lambda _v: self._refresh())
        self.cb_least.currentTextChanged.connect(lambda _t: self._refresh())
        self.le_label.textChanged.connect(lambda _t: self._refresh())
        self.chk_exclude_kpis.toggled.connect(lambda _c: self._update_affected())
        for sp in (self.sp_label_size, self.sp_value_size, self.sp_radius):
            sp.valueChanged.connect(lambda _v: self._on_style_spin_changed())
        for cb in (self.cb_label_font, self.cb_label_style, self.cb_label_align,
                   self.cb_value_font, self.cb_value_style):
            cb.currentIndexChanged.connect(lambda _i: self._on_style_combo_changed())
        self.cb_list_orientation.currentIndexChanged.connect(
            lambda _i: self._on_list_orientation_changed())
        self.btn_pick_bg_img.clicked.connect(self._pick_bg_image)
        self.btn_clear_bg_img.clicked.connect(self._clear_bg_image)
        self.sl_bg_opacity.valueChanged.connect(self._on_bg_opacity_changed)

    @staticmethod
    def _fill(combo: QComboBox, items: list) -> None:
        """Populate the widget."""
        want = combo.currentText()
        texts = [str(i) for i in items]
        with block_signals(combo):
            combo.clear()
            combo.addItems(texts)
            if want and want in texts:
                combo.setCurrentText(want)

    # -- Behaviour ---------------------------------------------------------

    def _checked_targets(self) -> list[str]:
        """Perform checked targets."""
        out: list[str] = []
        lw = getattr(self, "lw_targets", None)
        if lw is None:
            return out
        for i in range(lw.count()):
            it = lw.item(i)
            if it is not None and it.checkState() == Qt.Checked:
                uid = str(it.data(Qt.UserRole) or "").strip()
                if uid:
                    out.append(uid)
        return out

    def _set_checked_targets(self, uids) -> None:
        """Set checked targets."""
        want = {str(u or "").strip() for u in (uids or []) if str(u or "").strip()}
        lw = getattr(self, "lw_targets", None)
        if lw is None:
            return
        lw.blockSignals(True)
        try:
            for i in range(lw.count()):
                it = lw.item(i)
                if it is None:
                    continue
                uid = str(it.data(Qt.UserRole) or "").strip()
                it.setCheckState(Qt.Checked if uid in want else Qt.Unchecked)
        finally:
            lw.blockSignals(False)
        self._refresh_targets_count()

    def _set_all_targets(self, checked: bool) -> None:
        """Set all targets."""
        lw = getattr(self, "lw_targets", None)
        if lw is None:
            return
        state = Qt.Checked if checked else Qt.Unchecked
        lw.blockSignals(True)
        try:
            for i in range(lw.count()):
                it = lw.item(i)
                if it is not None:
                    it.setCheckState(state)
        finally:
            lw.blockSignals(False)
        self._on_targets_changed()

    def _refresh_targets_count(self) -> None:
        """Refresh targets count."""
        lbl = getattr(self, "lbl_targets_count", None)
        if lbl is not None:
            n = len(self._checked_targets())
            total = len(self._charts)
            lbl.setText(f"{n} of {total} selected" if total else "0 selected")

    def _on_targets_changed(self) -> None:
        """Handle the targets changed event."""
        self._refresh_targets_count()
        self._update_affected()

    def _sync_row_visibility(self) -> None:
        """Show ONLY rows relevant to the active Control and Affects scope."""
        scope_txt = str(self.cb_scope.currentText()).strip().lower()
        one_chart = scope_txt == "one chart"
        multi_chart = scope_txt == "multiple charts"
        has_charts = bool(self._charts)
        self._row_target.setVisible(one_chart and has_charts)
        self._row_targets.setVisible(multi_chart and has_charts)
        if hasattr(self, "_row_exclude_kpis"):
            self._row_exclude_kpis.setVisible(not one_chart and not multi_chart)
        widget_txt = str(self.cb_widget.currentText()).strip().lower()
        is_topn = widget_txt == "top_n"
        self._row_topn.setVisible(is_topn)
        self._row_least.setVisible(is_topn)
        if hasattr(self, "_row_list_orientation"):
            self._row_list_orientation.setVisible(widget_txt == "list")

    def _on_widget_changed(self, _widget: str) -> None:
        """Handle the widget changed event."""
        self._sync_row_visibility()
        self._refresh()
        self._update_affected()

    def _on_column_changed(self, column: str) -> None:
        """Handle the column changed event."""
        if not column:
            self.cb_widget.clear()
            self._sync_row_visibility()
            self._refresh()
            self._update_affected()
            return
        try:
            kinds = slicer_svc.available_widgets(self._df, column)
        except Exception:
            log.debug("available_widgets failed for %r", column, exc_info=True)
            kinds = ["list"]
        current = self.cb_widget.currentText()
        self._fill(self.cb_widget, kinds)
        if current not in kinds:
            self.cb_widget.setCurrentText(kinds[0] if kinds else "")
        self._sync_row_visibility()
        self._refresh()
        self._update_affected()

    def _on_scope_changed(self, _scope: str) -> None:
        """Handle the scope changed event."""
        if self.cb_scope.currentText() == "Multiple charts" and not self._checked_targets():
            cur_single = str(self.cb_target.currentData() or "").strip()
            if cur_single:
                self._set_checked_targets([cur_single])
        self._sync_row_visibility()
        self._update_affected()

    def _apply_presets(self) -> None:
        """Apply presets."""
        if not self._existing:
            if self._preset_scope and self.cb_scope.findText(str(self._preset_scope)) >= 0:
                self.cb_scope.setCurrentText(str(self._preset_scope))
            if self._preset_target:
                idx = self.cb_target.findData(str(self._preset_target))
                if idx >= 0:
                    self.cb_target.setCurrentIndex(idx)
                if self.cb_scope.currentText() == "Multiple charts":
                    self._set_checked_targets([str(self._preset_target)])
        self._refresh_targets_count()
        self._sync_row_visibility()
        self._update_affected()

    def _update_affected(self) -> None:
        """Update affected."""
        lbl = getattr(self, "lbl_affected", None)
        if lbl is None:
            return
        column = self.cb_column.currentText().strip()
        scope_txt = self.cb_scope.currentText()
        one_chart = scope_txt == "One chart"
        multi_chart = scope_txt == "Multiple charts"
        selected_targets = self._checked_targets()
        if not column or not self._recipes:
            lbl.setVisible(False)
            return
        draft = {
            "widget": self.cb_widget.currentText() or "list",
            "column": column,
            "values": ["__draft__"], "low": 0, "high": 1,
            "value": "__draft__", "n": 1,
            "scope": "chart" if one_chart else ("charts" if multi_chart else "report"),
            "target": str(self.cb_target.currentData() or "") if one_chart else "",
            "targets": selected_targets if multi_chart else [],
        }
        try:
            hits = slicer_svc.affected_charts(self._recipes, [draft])
        except Exception:
            log.debug("affected_charts failed for %r", column, exc_info=True)
            lbl.setVisible(False)
            return
        if one_chart:
            if not draft["target"]:
                text = "Pick the one chart this slicer will filter."
            else:
                title = next((str(t or u) for u, t, _f in self._charts
                              if u == draft["target"]), draft["target"])
                text = f"Filters 1 chart: {title}"
        elif multi_chart:
            if not selected_targets:
                text = "Pick at least one chart this slicer will filter."
            else:
                title_map = {str(u): str(t or u) for u, t, _f in self._charts}
                names = [title_map.get(u, u) for u in selected_targets]
                shown = ", ".join(names[:3])
                extra = f" +{len(names) - 3} more" if len(names) > 3 else ""
                noun = "chart" if len(names) == 1 else "charts"
                text = f"Filters {len(names)} {noun}: {shown}{extra}"
        else:
            kpi_note = ("KPI cards excluded"
                        if self.chk_exclude_kpis.isChecked()
                        else "KPI, and cascading slicer")
            text = (f"Filters all {len(hits)} charts "
                    f"(a whole-report slicer applies to every chart, {kpi_note}).")
        lbl.setText(text)
        lbl.setVisible(True)

    def _load_existing(self) -> None:
        """Load existing slicer settings, preserving cross-table/missing columns safely."""
        s = self._existing
        if not s:
            return
        column = str(s.get("column") or "")
        if column:
            if column in self._columns:
                self.cb_column.setCurrentText(column)
            else:
                # Try matching bare <-> table-qualified names across multi-table frames
                bare = column.rsplit(".", 1)[-1]
                matched = next(
                    (c for c in self._columns if c.rsplit(".", 1)[-1] == bare),
                    None,
                )
                if matched:
                    self.cb_column.setCurrentText(matched)
                else:
                    # Keep the original column visible instead of silently resetting to index 0
                    self.cb_column.addItem(column)
                    self._columns.append(column)
                    self.cb_column.setCurrentText(column)
                    self.cb_column.setToolTip(
                        f"Column '{column}' is not in the currently active table view; "
                        "keep it or pick a replacement column."
                    )
        self._on_column_changed(self.cb_column.currentText())
        widget = str(s.get("widget") or "")
        if widget:
            idx_w = self.cb_widget.findText(widget)
            if idx_w >= 0:
                self.cb_widget.setCurrentIndex(idx_w)
        existing_scope = str(s.get("scope") or "report").lower()
        if existing_scope == "charts":
            self.cb_scope.setCurrentText("Multiple charts")
        elif existing_scope == "chart":
            self.cb_scope.setCurrentText("One chart")
        else:
            self.cb_scope.setCurrentText("Whole report")
        target = str(s.get("target") or "")
        if target:
            idx = self.cb_target.findData(target)
            if idx >= 0:
                self.cb_target.setCurrentIndex(idx)
        raw_targets = s.get("targets") if isinstance(s.get("targets"), (list, tuple, set)) else []
        target_set = [str(t) for t in raw_targets if str(t or "").strip()]
        if not target_set and target and existing_scope == "charts":
            target_set = [target]
        self._set_checked_targets(target_set)
        spec = s.get("spec") or {}
        if spec.get("n"):
            self.cb_topn.setValue(int(spec["n"]))
        if spec.get("least"):
            self.cb_least.setCurrentText("Smallest")
        if s.get("label"):
            self.le_label.setText(str(s["label"]))
        self.chk_exclude_kpis.setChecked(s.get("affect_kpis", True) is False)

    def accept(self) -> None:
        """Validate and accept the dialog."""
        scope_txt = self.cb_scope.currentText()
        if scope_txt == "One chart" and self._charts:
            if not str(self.cb_target.currentData() or "").strip():
                QMessageBox.warning(self, "Slicer", "Pick the chart this slicer should filter.")
                return
        elif scope_txt == "Multiple charts" and self._charts:
            if not self._checked_targets():
                QMessageBox.warning(self, "Slicer", "Select at least one chart for this slicer to filter.")
                return
        super().accept()

    def _current_args(self) -> dict:
        """Perform current args."""
        scope_txt = self.cb_scope.currentText()
        if scope_txt == "One chart":
            scope = "chart"
            target = self.cb_target.currentData() or ""
            targets = [target] if target else []
        elif scope_txt == "Multiple charts":
            scope = "charts"
            targets = self._checked_targets()
            target = targets[0] if len(targets) == 1 else ""
        else:
            scope = "report"
            target = ""
            targets = []
        return {
            "column": self.cb_column.currentText().strip(),
            "widget_kind": self.cb_widget.currentText().strip() or "list",
            "scope": scope,
            "target": target,
            "targets": targets,
            "label": self.le_label.text().strip(),
            "n": int(self.cb_topn.value()),
            "least": self.cb_least.currentText() == "Smallest",
            "affect_kpis": not self.chk_exclude_kpis.isChecked(),
        }

    def _refresh(self) -> None:
        """Refresh the widget."""
        try:
            column = self.cb_column.currentText()
            title_txt = self.le_label.text().strip() or column or "Filter"
            self.lbl_preview_head.setText(f"Preview — {title_txt}")
            self._paint_preview_style()
            if not column:
                self.lbl_preview.setText("--")
                return
            widget = self.cb_widget.currentText().lower()
            if widget in ("slider", "date_range"):
                bounds = numeric_bounds(self._df, column)
                if bounds:
                    self.lbl_preview.setText(
                        f"Range {bounds.get('min')} – {bounds.get('max')}")
                else:
                    self.lbl_preview.setText("No usable range on this column")
                return
            if widget == "top_n":
                self.lbl_preview.setText(
                    f"Top {int(self.cb_topn.value())} by {column} "
                    f"({self.cb_least.currentText().lower()})")
                return
            values = distinct_values(self._df, column)
            if not values:
                self.lbl_preview.setText("No values in this column")
                return
            shown = [str(v) for v in values[:8]]
            text = ", ".join(shown)
            more = len(values) - len(shown)
            if more > 0:
                text += f" ... +{more} more"
            if widget == "search":
                text = f"Live autocomplete & search (substring, /regex/, >N) across: {text}"
            self.lbl_preview.setText(text)
        except Exception:
            log.debug("slicer preview failed", exc_info=True)
            self.lbl_preview.setText("--")

    def result_slicer(self) -> dict:
        """The finished slicer definition, ready to store."""
        args = self._current_args()
        slicer = slicer_svc.make_slicer(**args)
        existing = self._existing if isinstance(self._existing, dict) else {}
        if existing.get("uid"):
            slicer["uid"] = existing["uid"]
        if existing.get("page"):
            slicer["page"] = existing["page"]
        same_ctrl = (existing.get("column") == args["column"] and
                     str(existing.get("widget") or "").lower() == str(args["widget_kind"]).lower())
        old_spec = existing.get("spec") if isinstance(existing.get("spec"), dict) else {}
        if same_ctrl and old_spec:
            for k in ("values", "value", "low", "high"):
                if k in old_spec:
                    slicer["spec"][k] = old_spec[k]
        clean = {
            key: value for key, value in self._style_override.items()
            if value not in (None, "")
        }
        if clean:
            slicer["style"] = clean
        if args["widget_kind"] == "slider":
            bounds = numeric_bounds(self._df, args["column"])
            if bounds:
                slicer["spec"]["min"] = bounds.get("min")
                slicer["spec"]["max"] = bounds.get("max")
                slicer["spec"]["bounds_kind"] = bounds.get("kind", "numeric")
                if not same_ctrl:
                    slicer["spec"]["low"] = None
                    slicer["spec"]["high"] = None
        return slicer
