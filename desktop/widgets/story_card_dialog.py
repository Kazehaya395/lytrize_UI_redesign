"""desktop/widgets/story_card_dialog.py -- Add/edit standalone text & image story cards."""
from __future__ import annotations

import base64
import mimetypes
import uuid
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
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


class StoryCardDialog(QDialog):
    """Dialog to configure a standalone text, image, or combined storytelling card."""

    def __init__(self, parent=None, *, existing: Optional[dict] = None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._existing = dict(existing or {})
        self._uid = str(self._existing.get("uid") or f"card_{uuid.uuid4().hex[:8]}")
        self._image_uri: str = str(
            self._existing.get("image_uri") or self._existing.get("data_uri") or ""
        )
        self._custom_bg: str = str(self._existing.get("bg_color") or "")
        self._bg_opacity: int = (
            int(self._existing["bg_opacity"])
            if self._existing.get("bg_opacity") is not None
            else (0 if self._custom_bg.strip().lower() == "transparent" else 100)
        )
        self._bg_opacity = max(0, min(100, self._bg_opacity))
        self._syncing_bg: bool = False
        self._custom_text: str = str(self._existing.get("text_color") or "")
        self._custom_title: str = str(self._existing.get("title_color") or "")
        self._custom_accent: str = str(self._existing.get("accent_color") or "")

        self.setWindowTitle("Edit Story / Visual Card" if existing else "Add Story / Visual Card")
        self.setMinimumSize(540, 520)
        self._build_ui()
        self._load_existing()

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel(
            "Create a standalone text callout, background image banner, or combined "
            "storytelling block anywhere on your dashboard."
        )
        intro.setWordWrap(True)
        intro.setProperty("class", "muted")
        root.addWidget(intro)

        self.tabs = QTabWidget()

        # Tab 1: Text Content
        tab_text = QWidget()
        tf = QFormLayout(tab_text)
        tf.setSpacing(8)

        self.txt_title = QLineEdit()
        self.txt_title.setPlaceholderText("Optional heading (e.g. Executive Summary)")
        tf.addRow("Heading:", self.txt_title)

        self.txt_body = QPlainTextEdit()
        self.txt_body.setPlaceholderText(
            "Write narrative insights, key takeaways, annotations, or leave blank "
            "for a pure image card…"
        )
        self.txt_body.setMinimumHeight(120)
        tf.addRow("Story text:", self.txt_body)

        size_row = QHBoxLayout()
        self.spn_title_size = QSpinBox()
        self.spn_title_size.setRange(10, 64)
        self.spn_title_size.setSuffix(" px")
        self.spn_title_size.setValue(18)
        self.spn_font_size = QSpinBox()
        self.spn_font_size.setRange(9, 48)
        self.spn_font_size.setSuffix(" px")
        self.spn_font_size.setValue(14)
        size_row.addWidget(QLabel("Title:"))
        size_row.addWidget(self.spn_title_size)
        size_row.addSpacing(12)
        size_row.addWidget(QLabel("Body:"))
        size_row.addWidget(self.spn_font_size)
        size_row.addStretch()
        tf.addRow("Font sizes:", size_row)

        align_row = QHBoxLayout()
        self.cmb_align = QComboBox()
        self.cmb_align.addItems(["left", "center", "right"])
        self.cmb_valign = QComboBox()
        self.cmb_valign.addItems(["top", "center", "bottom"])
        self.cmb_valign.setCurrentText("center")
        align_row.addWidget(QLabel("Horiz:"))
        align_row.addWidget(self.cmb_align)
        align_row.addSpacing(12)
        align_row.addWidget(QLabel("Vert:"))
        align_row.addWidget(self.cmb_valign)
        align_row.addStretch()
        tf.addRow("Alignment:", align_row)

        tc_row = QHBoxLayout()
        self.btn_text_color = QPushButton("Custom Text Colour…")
        self.btn_text_color.clicked.connect(self._on_pick_text_color)
        self.btn_text_auto = QPushButton("Auto")
        self.btn_text_auto.clicked.connect(self._on_reset_text_color)
        tc_row.addWidget(self.btn_text_color)
        tc_row.addWidget(self.btn_text_auto)
        tc_row.addStretch()
        tf.addRow("Text colour:", tc_row)

        t_bg_row = QHBoxLayout()
        self.cmb_text_bg_mode = QComboBox()
        self.cmb_text_bg_mode.addItems(["Theme Card", "Transparent", "Custom Colour"])
        self.btn_text_bg_color = QPushButton("Pick…")
        self.btn_text_bg_color.clicked.connect(self._on_pick_bg_color)
        self.cmb_text_bg_mode.currentTextChanged.connect(self._on_bg_mode_changed)
        t_bg_row.addWidget(self.cmb_text_bg_mode)
        t_bg_row.addWidget(self.btn_text_bg_color)
        t_bg_row.addStretch()
        tf.addRow("Background:", t_bg_row)

        t_bg_op_row = QHBoxLayout()
        self.sld_text_bg_opacity = QSlider(Qt.Horizontal)
        self.sld_text_bg_opacity.setRange(0, 100)
        self.sld_text_bg_opacity.setValue(100)
        self.lbl_text_bg_opacity = QLabel("100%")
        self.sld_text_bg_opacity.valueChanged.connect(self._on_bg_opacity_changed)
        t_bg_op_row.addWidget(self.sld_text_bg_opacity, stretch=1)
        t_bg_op_row.addWidget(self.lbl_text_bg_opacity)
        tf.addRow("Bg opacity:", t_bg_op_row)

        self.tabs.addTab(tab_text, "📝 Text && Typography")

        # Tab 2: Background Image & Appearance
        tab_vis = QWidget()
        vf = QFormLayout(tab_vis)
        vf.setSpacing(8)

        img_bar = QHBoxLayout()
        self.btn_choose_img = QPushButton("🖼️ Choose Image…")
        self.btn_choose_img.clicked.connect(self._on_pick_image)
        self.btn_clear_img = QPushButton("Clear")
        self.btn_clear_img.clicked.connect(self._on_clear_image)
        self.lbl_img_status = QLabel("No image selected")
        self.lbl_img_status.setProperty("class", "faint")
        img_bar.addWidget(self.btn_choose_img)
        img_bar.addWidget(self.btn_clear_img)
        img_bar.addWidget(self.lbl_img_status, stretch=1)
        vf.addRow("Background image:", img_bar)

        self.cmb_fit = QComboBox()
        self.cmb_fit.addItems(["stretch", "cover", "contain"])
        vf.addRow("Image fit:", self.cmb_fit)

        op_row = QHBoxLayout()
        self.sld_opacity = QSlider(Qt.Horizontal)
        self.sld_opacity.setRange(5, 100)
        self.sld_opacity.setValue(85)
        self.lbl_opacity = QLabel("85%")
        self.sld_opacity.valueChanged.connect(lambda v: self.lbl_opacity.setText(f"{v}%"))
        op_row.addWidget(self.sld_opacity, stretch=1)
        op_row.addWidget(self.lbl_opacity)
        vf.addRow("Image opacity:", op_row)

        self.cmb_scrim = QComboBox()
        self.cmb_scrim.addItems(["none", "dark", "light"])
        vf.addRow("Text scrim:", self.cmb_scrim)

        bg_row = QHBoxLayout()
        self.cmb_bg_mode = QComboBox()
        self.cmb_bg_mode.addItems(["Theme Card", "Transparent", "Custom Colour"])
        self.btn_bg_color = QPushButton("Pick…")
        self.btn_bg_color.clicked.connect(self._on_pick_bg_color)
        self.cmb_bg_mode.currentTextChanged.connect(self._on_bg_mode_changed)
        bg_row.addWidget(self.cmb_bg_mode)
        bg_row.addWidget(self.btn_bg_color)
        bg_row.addStretch()
        vf.addRow("Card surface:", bg_row)

        bg_op_row = QHBoxLayout()
        self.sld_bg_opacity = QSlider(Qt.Horizontal)
        self.sld_bg_opacity.setRange(0, 100)
        self.sld_bg_opacity.setValue(100)
        self.lbl_bg_opacity = QLabel("100%")
        self.sld_bg_opacity.valueChanged.connect(self._on_bg_opacity_changed)
        bg_op_row.addWidget(self.sld_bg_opacity, stretch=1)
        bg_op_row.addWidget(self.lbl_bg_opacity)
        vf.addRow("Bg opacity:", bg_op_row)

        ac_row = QHBoxLayout()
        self.btn_accent_color = QPushButton("Custom Accent Colour…")
        self.btn_accent_color.clicked.connect(self._on_pick_accent_color)
        self.btn_accent_auto = QPushButton("Auto")
        self.btn_accent_auto.clicked.connect(self._on_reset_accent_color)
        ac_row.addWidget(self.btn_accent_color)
        ac_row.addWidget(self.btn_accent_auto)
        ac_row.addStretch()
        vf.addRow("Accent colour:", ac_row)

        box_row = QHBoxLayout()
        self.spn_radius = QSpinBox()
        self.spn_radius.setRange(0, 32)
        self.spn_radius.setSuffix(" px")
        self.spn_radius.setValue(12)
        self.spn_padding = QSpinBox()
        self.spn_padding.setRange(0, 48)
        self.spn_padding.setSuffix(" px")
        self.spn_padding.setValue(16)
        box_row.addWidget(QLabel("Radius:"))
        box_row.addWidget(self.spn_radius)
        box_row.addSpacing(12)
        box_row.addWidget(QLabel("Padding:"))
        box_row.addWidget(self.spn_padding)
        box_row.addStretch()
        vf.addRow("Spacing & shape:", box_row)

        self.chk_border = QCheckBox("Show card border")
        self.chk_border.setChecked(False)
        self.chk_shadow = QCheckBox("Subtle elevation shadow")
        self.chk_shadow.setChecked(True)
        vf.addRow("", self.chk_border)
        vf.addRow("", self.chk_shadow)

        self.tabs.addTab(tab_vis, "🎨 Background Image && Style")
        root.addWidget(self.tabs, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok_btn = buttons.button(QDialogButtonBox.Ok)
        if ok_btn is not None:
            ok_btn.setText("Save Card" if self._existing else "Add Card to Canvas")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _load_existing(self) -> None:
        """Load existing."""
        e = self._existing
        self.txt_title.setText(str(e.get("title") or ""))
        self.txt_body.setPlainText(str(e.get("text") or ""))
        self.spn_title_size.setValue(int(e.get("title_size", 18) or 18))
        self.spn_font_size.setValue(int(e.get("font_size", 14) or 14))
        self.cmb_align.setCurrentText(str(e.get("text_align") or "left").lower())
        self.cmb_valign.setCurrentText(str(e.get("valign") or "center").lower())
        raw_fit = str(e.get("image_fit") or "stretch").strip().lower()
        if raw_fit == "fill":
            raw_fit = "stretch"
        self.cmb_fit.setCurrentText(raw_fit if raw_fit in ("stretch", "cover", "contain") else "stretch")
        op = int(e.get("image_opacity", 85) if e.get("image_opacity") is not None else 85)
        self.sld_opacity.setValue(max(5, min(100, op)))
        self.cmb_scrim.setCurrentText(str(e.get("overlay_scrim") or "none").lower())
        self.spn_radius.setValue(int(e.get("border_radius", 12) if e.get("border_radius") is not None else 12))
        self.spn_padding.setValue(int(e.get("padding", 16) if e.get("padding") is not None else 16))
        self.chk_border.setChecked(bool(e.get("show_border", False)))
        self.chk_shadow.setChecked(bool(e.get("show_shadow", True)))

        bg = str(self._custom_bg or "").strip()
        if bg.lower() == "transparent" or self._bg_opacity == 0:
            mode = "Transparent"
            self._bg_opacity = 0
        elif bg and bg.lower() != "auto":
            mode = "Custom Colour"
        else:
            mode = "Theme Card"
        self._apply_bg_controls(mode, self._bg_opacity)
        self._refresh_image_status()
        self._refresh_text_color_btn()
        self._refresh_accent_color_btn()

    def _refresh_image_status(self) -> None:
        """Refresh image status."""
        if self._image_uri:
            kb = max(1, len(self._image_uri) // 1024)
            self.lbl_img_status.setText(f"✅ Image attached (~{kb} KB)")
            self.btn_clear_img.setEnabled(True)
        else:
            self.lbl_img_status.setText("No image selected")
            self.btn_clear_img.setEnabled(False)

    def _refresh_text_color_btn(self) -> None:
        """Refresh text color btn."""
        if self._custom_text and self._custom_text.lower() != "auto":
            self.btn_text_color.setText(f"Text: {self._custom_text}")
        else:
            self.btn_text_color.setText("Custom Text Colour…")

    def _on_pick_image(self) -> None:
        """Handle the pick image event."""
        from desktop.widgets.image_file_dialog import pick_image_file
        fp = pick_image_file(
            self,
            "Choose Card Background Image",
            str(Path.home()),
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.svg);;All Files (*)",
        )
        if not fp:
            return
        try:
            self._image_uri = _encode_image_file(fp)
            self._refresh_image_status()
        except Exception as exc:
            QMessageBox.warning(self, "Image Error", f"Could not load image:\n{exc}")

    def _on_clear_image(self) -> None:
        """Handle the clear image event."""
        self._image_uri = ""
        self._refresh_image_status()

    def _apply_bg_controls(self, mode: str, opacity: int) -> None:
        """Synchronize background mode, colour swatch, and opacity across both tabs."""
        self._syncing_bg = True
        try:
            op = max(0, min(100, int(opacity)))
            self._bg_opacity = op
            for cmb in (self.cmb_text_bg_mode, self.cmb_bg_mode):
                cmb.setCurrentText(mode)
            is_custom = mode == "Custom Colour"
            bg_css = (
                f"background:{self._custom_bg};"
                if (is_custom and self._custom_bg and self._custom_bg.lower() not in ("auto", "transparent"))
                else ""
            )
            for btn in (self.btn_text_bg_color, self.btn_bg_color):
                btn.setEnabled(is_custom)
                btn.setStyleSheet(bg_css)
            for sld in (self.sld_text_bg_opacity, self.sld_bg_opacity):
                sld.setValue(op)
            lbl_text = "0% (Transparent)" if op == 0 else f"{op}%"
            self.lbl_text_bg_opacity.setText(lbl_text)
            self.lbl_bg_opacity.setText(lbl_text)
        finally:
            self._syncing_bg = False

    def _on_bg_mode_changed(self, mode: str) -> None:
        """Keep both tabs in sync when background surface mode changes."""
        if self._syncing_bg:
            return
        if mode == "Transparent":
            self._apply_bg_controls("Transparent", 0)
            self.chk_shadow.setChecked(False)
        else:
            next_op = 100 if self._bg_opacity == 0 else self._bg_opacity
            self._apply_bg_controls(mode, next_op)

    def _on_bg_opacity_changed(self, value: int) -> None:
        """Keep both tabs in sync when background opacity slider changes."""
        if self._syncing_bg:
            return
        op = max(0, min(100, int(value)))
        cur_mode = self.cmb_bg_mode.currentText()
        if op == 0:
            self._apply_bg_controls("Transparent", 0)
            self.chk_shadow.setChecked(False)
        else:
            next_mode = (
                "Custom Colour"
                if (cur_mode == "Transparent" and self._custom_bg and self._custom_bg.lower() not in ("auto", "transparent"))
                else ("Theme Card" if cur_mode == "Transparent" else cur_mode)
            )
            self._apply_bg_controls(next_mode, op)

    def _on_pick_bg_color(self) -> None:
        """Handle the pick bg color event."""
        picked = QColorDialog.getColor(parent=self, title="Choose Card Background Colour")
        if picked.isValid():
            self._custom_bg = picked.name()
            next_op = 100 if self._bg_opacity == 0 else self._bg_opacity
            self._apply_bg_controls("Custom Colour", next_op)

    def _on_pick_text_color(self) -> None:
        """Handle the pick text color event."""
        picked = QColorDialog.getColor(parent=self, title="Choose Card Text Colour")
        if picked.isValid():
            self._custom_text = picked.name()
            self._custom_title = picked.name()
            self._refresh_text_color_btn()

    def _on_reset_text_color(self) -> None:
        """Handle the reset text color event."""
        self._custom_text = "auto"
        self._custom_title = "auto"
        self._refresh_text_color_btn()

    def _refresh_accent_color_btn(self) -> None:
        """Refresh accent color btn."""
        if self._custom_accent and self._custom_accent.lower() != "auto":
            self.btn_accent_color.setText(f"Accent: {self._custom_accent}")
            self.btn_accent_color.setStyleSheet(
                f"border-left: 6px solid {self._custom_accent};"
            )
        else:
            self.btn_accent_color.setText("Custom Accent Colour…")
            self.btn_accent_color.setStyleSheet("")

    def _on_pick_accent_color(self) -> None:
        """Handle the pick accent color event."""
        picked = QColorDialog.getColor(parent=self, title="Choose Card Accent Colour")
        if picked.isValid():
            self._custom_accent = picked.name()
            self._refresh_accent_color_btn()

    def _on_reset_accent_color(self) -> None:
        """Handle the reset accent color event."""
        self._custom_accent = "auto"
        self._refresh_accent_color_btn()

    def _on_accept(self) -> None:
        """Handle the accept event."""
        title = self.txt_title.text().strip()
        body = self.txt_body.toPlainText().strip()
        if not title and not body and not self._image_uri:
            QMessageBox.warning(
                self, "Empty Card",
                "Add a heading, story text, or a background image before saving.",
            )
            return
        self.accept()

    def result_card(self) -> dict[str, Any]:
        """Perform result card."""
        mode = self.cmb_bg_mode.currentText()
        bg_op = int(self.sld_bg_opacity.value())
        if mode == "Transparent" or bg_op == 0:
            bg = "transparent"
            bg_op = 0
        elif mode == "Custom Colour" and self._custom_bg:
            bg = self._custom_bg
        else:
            bg = "auto"

        return {
            "uid": self._uid,
            "title": self.txt_title.text().strip(),
            "text": self.txt_body.toPlainText(),
            "image_uri": self._image_uri,
            "image_fit": self.cmb_fit.currentText(),
            "image_opacity": int(self.sld_opacity.value()),
            "overlay_scrim": self.cmb_scrim.currentText(),
            "bg_color": bg,
            "bg_opacity": bg_op,
            "accent_color": self._custom_accent or "auto",
            "text_color": self._custom_text or "auto",
            "title_color": self._custom_title or self._custom_text or "auto",
            "title_size": int(self.spn_title_size.value()),
            "font_size": int(self.spn_font_size.value()),
            "text_align": self.cmb_align.currentText(),
            "valign": self.cmb_valign.currentText(),
            "border_radius": int(self.spn_radius.value()),
            "padding": int(self.spn_padding.value()),
            "show_border": bool(self.chk_border.isChecked()),
            "show_shadow": bool(self.chk_shadow.isChecked()),
        }
