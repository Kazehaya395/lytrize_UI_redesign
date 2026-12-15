"""Resizable multi-page tab bar widgets for Board Canvas (``DashboardPage``).

Extracted from ``desktop/pages/dashboard_page.py`` to keep the dashboard page
controller focused on board state and orchestration.
"""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QMovie,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QSizePolicy,
    QToolButton,
)

log = logging.getLogger(__name__)


class _ResizableTabButton(QToolButton):
    """Page tab button with custom painting (9-way text align, image/GIF fill,
    clean active border when image is present) and bottom-right corner drag-resize."""

    resized = Signal(int, int)

    _GRIP = 11

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("class", "lyTab")
        self.setCheckable(True)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self._tab_style: dict = {}
        self._accent: str = "#6163df"
        self._pixmap_provider = None
        self._preview_mode: bool = False
        self._hovered: bool = False
        self._dragging: bool = False
        self._drag_origin = None
        self._drag_start_size = None

    def set_visual_config(self, accent: str, tab_style: dict, pixmap_provider, preview: bool = False) -> None:
        self._accent = str(accent or "#6163df").strip() or "#6163df"
        self._tab_style = dict(tab_style or {})
        self._pixmap_provider = pixmap_provider
        self._preview_mode = bool(preview)
        self._apply_dimensions()
        self.update()

    def _apply_dimensions(self) -> None:
        try:
            w = int(self._tab_style.get("ex_tab_width") or 0)
        except (TypeError, ValueError):
            w = 0
        try:
            h = int(self._tab_style.get("ex_tab_height") or 0)
        except (TypeError, ValueError):
            h = 0
        if w >= 40:
            self.setFixedWidth(min(320, w))
        else:
            self.setMinimumWidth(48)
            self.setMaximumWidth(16777215)
        if h >= 28:
            self.setFixedHeight(min(200, h))
        else:
            self.setMinimumHeight(32)
            self.setMaximumHeight(16777215)
        self.updateGeometry()

    def _in_grip(self, pos) -> bool:
        if self._preview_mode:
            return False
        return (pos.x() >= self.width() - self._GRIP and pos.y() >= self.height() - self._GRIP)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        if not self._dragging:
            self.setCursor(Qt.PointingHandCursor)
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._in_grip(event.position().toPoint()):
            self._dragging = True
            self._drag_origin = event.globalPosition().toPoint()
            self._drag_start_size = (self.width(), self.height())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragging and self._drag_origin is not None and self._drag_start_size is not None:
            delta = event.globalPosition().toPoint() - self._drag_origin
            nw = max(48, min(320, self._drag_start_size[0] + delta.x()))
            nh = max(28, min(200, self._drag_start_size[1] + delta.y()))
            self.setFixedSize(nw, nh)
            self.update()
            event.accept()
            return
        if self._in_grip(event.position().toPoint()):
            self.setCursor(Qt.SizeFDiagCursor)
        else:
            self.setCursor(Qt.PointingHandCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._dragging and event.button() == Qt.LeftButton:
            self._dragging = False
            nw, nh = self.width(), self.height()
            self._drag_origin = None
            self._drag_start_size = None
            self.resized.emit(nw, nh)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def sizeHint(self) -> QSize:  # noqa: N802
        base = super().sizeHint()
        ts = self._tab_style
        try:
            w = int(ts.get("ex_tab_width") or 0)
        except (TypeError, ValueError):
            w = 0
        try:
            h = int(ts.get("ex_tab_height") or 0)
        except (TypeError, ValueError):
            h = 0
        return QSize(
            min(320, w) if w >= 40 else max(56, base.width() + 24),
            min(200, h) if h >= 28 else max(32, base.height() + 10),
        )

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        ts = self._tab_style
        rect = QRectF(1.0, 1.0, max(1.0, self.width() - 2.0), max(1.0, self.height() - 2.0))
        style_kind = str(ts.get("ex_tab_style") or "pills").lower()
        radius = 0.0 if style_kind == "underline" else min(10.0, rect.height() / 2.0)

        path = QPainterPath()
        if radius > 0:
            path.addRoundedRect(rect, radius, radius)
        else:
            path.addRect(rect)

        accent_hex = str(ts.get("ex_tab_active_bg") or self._accent or "#6163df").strip() or "#6163df"
        accent_col = QColor(accent_hex)
        if not accent_col.isValid():
            accent_col = QColor("#6163df")

        pixmap = self._pixmap_provider() if callable(self._pixmap_provider) else None
        has_img = pixmap is not None and not pixmap.isNull()

        # 1. Background fill (only when no image is set, avoiding Active Fill vs Image conflict)
        if not has_img:
            if self.isChecked() and style_kind != "underline":
                fill_col = QColor(str(ts.get("ex_tab_active_bg") or "").strip())
                if fill_col.isValid():
                    p.fillPath(path, fill_col)
                else:
                    glow = QColor(accent_col)
                    glow.setAlpha(42)
                    p.fillPath(path, glow)
            elif self._hovered:
                hov = QColor(accent_col)
                hov.setAlpha(28)
                p.fillPath(path, hov)

        # 2. Background image / GIF clipped to button shape at Image Opacity
        if has_img:
            try:
                opacity = max(0.0, min(1.0, int(ts.get("ex_tab_image_opacity") if ts.get("ex_tab_image_opacity") is not None else 45) / 100.0))
            except (TypeError, ValueError):
                opacity = 0.45
            p.save()
            p.setClipPath(path)
            p.setOpacity(opacity)
            scaled = pixmap.scaled(
                int(max(1, rect.width())),
                int(max(1, rect.height())),
                Qt.KeepAspectRatioByExpanding,
                Qt.SmoothTransformation,
            )
            sx = max(0, (scaled.width() - int(rect.width())) // 2)
            sy = max(0, (scaled.height() - int(rect.height())) // 2)
            p.drawPixmap(rect.topLeft(), scaled, QRectF(sx, sy, rect.width(), rect.height()))
            p.restore()

        # 3. Border / underline highlight
        if style_kind == "underline":
            if self.isChecked():
                p.setPen(QPen(accent_col, 2.5))
                p.drawLine(int(rect.left()), int(rect.bottom()), int(rect.right()), int(rect.bottom()))
        else:
            if self.isChecked():
                p.setPen(QPen(accent_col, 2.2))
            elif self._hovered:
                p.setPen(QPen(accent_col, 1.5))
            else:
                bd = QColor(128, 128, 128, 100)
                p.setPen(QPen(bd, 1.2))
            p.drawPath(path)

        # 4. Text label with full 9-way alignment (Left/Center/Right x Top/Middle/Bottom)
        text = self.text()
        if text and text.strip():
            font = QFont(self.font())
            fam = str(ts.get("ex_tab_font") or "").strip()
            if fam:
                font.setFamily(fam)
            fstyle = str(ts.get("ex_tab_font_style") or "Bold").strip().lower()
            font.setBold("bold" in fstyle or self.isChecked())
            font.setItalic("italic" in fstyle)
            try:
                fsize = max(8, min(28, int(ts.get("ex_tab_size") or 13)))
            except (TypeError, ValueError):
                fsize = 13
            font.setPixelSize(fsize)
            p.setFont(font)

            if self.isChecked():
                raw_active_tc = str(ts.get("ex_tab_active_text") or "").strip()
                raw_active_bg = str(ts.get("ex_tab_active_bg") or "").strip()
                tc = QColor(raw_active_tc)
                # Guard against legacy dark-mode default ("#ffffff") on a light
                # translucent pill (no solid active fill) or light solid fill.
                bg_col = QColor(raw_active_bg) if raw_active_bg else QColor()
                is_light_surface = (
                    (bg_col.isValid() and bg_col.lightness() > 155)
                    or (not bg_col.isValid() and not has_img and self.palette().window().color().lightness() > 140)
                )
                if not tc.isValid():
                    tc = QColor("#0f172a") if is_light_surface else QColor("#ffffff")
                elif is_light_surface and raw_active_tc.lower() in ("#fff", "#ffffff", "white"):
                    tc = QColor("#0f172a")
            else:
                tc = QColor(str(ts.get("ex_tab_text") or "").strip())
            if not tc.isValid():
                tc = self.palette().windowText().color()
            p.setPen(tc)

            halign = str(ts.get("ex_tab_align") or "center").strip().lower()
            valign = str(ts.get("ex_tab_valign") or "middle").strip().lower()
            hflag = {"left": Qt.AlignLeft, "center": Qt.AlignHCenter, "right": Qt.AlignRight}.get(halign, Qt.AlignHCenter)
            vflag = {"top": Qt.AlignTop, "middle": Qt.AlignVCenter, "bottom": Qt.AlignBottom}.get(valign, Qt.AlignVCenter)
            text_rect = rect.adjusted(8.0, 4.0, -8.0, -4.0)
            p.drawText(text_rect, int(hflag | vflag), text)

        # 5. Subtle corner resize grip on hover (Edit mode only)
        if self._hovered and not self._preview_mode:
            grip_col = QColor(accent_col)
            grip_col.setAlpha(185)
            p.setPen(QPen(grip_col, 1.3))
            r, b = int(rect.right()) - 2, int(rect.bottom()) - 2
            p.drawLine(r - 7, b, r, b - 7)
            p.drawLine(r - 4, b, r, b - 4)


class _PageTabBar(QFrame):
    """Browser-style tab strip for the dashboard's pages.

    Supports drag-resizable page buttons, 9-way text alignment, live PNG/GIF
    backgrounds, and 6-zone placement synced with Preview and HTML export.
    """

    page_selected = Signal(str)
    page_added = Signal()
    page_renamed = Signal(str)     # pid
    page_deleted = Signal(str)     # pid
    page_duplicated = Signal(str)  # pid
    tab_resized = Signal(int, int) # width, height

    _DEFAULT_ACCENT = "#6163df"

    @staticmethod
    def _accent_rgba(accent: str, alpha: float) -> str:
        raw = str(accent or "").strip()
        hexpart = raw[1:] if raw.startswith("#") else raw
        try:
            if len(hexpart) == 3:
                hexpart = "".join(ch * 2 for ch in hexpart)
            if len(hexpart) != 6:
                raise ValueError
            r, g, b = (int(hexpart[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            r, g, b = (97, 99, 223)
        return f"rgba({r},{g},{b},{alpha})"

    @classmethod
    def _qss(cls, accent: str) -> str:
        accent = str(accent or cls._DEFAULT_ACCENT).strip() or cls._DEFAULT_ACCENT
        softer = cls._accent_rgba(accent, 0.10)
        return f"""
    QFrame#pageTabBar {{ background: transparent; border: none; }}
    QToolButton#pageTabAdd {{
        padding: 4px 12px; border: 1.5px dashed rgba(128,128,128,.5);
        border-radius: 8px; background: transparent; color: palette(window-text);
        font-size: 13px; font-weight: 700; min-height: 30px;
    }}
    QToolButton#pageTabAdd:hover {{ background: {softer}; border-color: {accent}; }}
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("pageTabBar")
        self._accent = self._DEFAULT_ACCENT
        self._tab_style: dict = {}
        self._hpos: str = "left"
        self._preview_mode: bool = False
        self._bg_uri: str = ""
        self._bg_pixmap: Optional[QPixmap] = None
        self._bg_movie: Optional[QMovie] = None
        self._bg_buffer: Optional[QBuffer] = None
        self._bg_bytes: Optional[QByteArray] = None
        self.setStyleSheet(self._qss(self._accent))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(2, 2, 2, 2)
        self._row.setSpacing(6)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._add = QToolButton()
        self._add.setObjectName("pageTabAdd")
        self._add.setText("+")
        self._add.setToolTip("Add a page")
        self._add.setCursor(Qt.PointingHandCursor)
        self._add.clicked.connect(self.page_added.emit)
        self._tab_buttons = {}
        self._pages = []
        self._active_pid = ""

    def _current_bg_pixmap(self) -> Optional[QPixmap]:
        if self._bg_movie is not None:
            pm = self._bg_movie.currentPixmap()
            if not pm.isNull():
                return pm
        return self._bg_pixmap

    def _load_bg_media(self, uri: str) -> None:
        uri = str(uri or "").strip()
        if uri == self._bg_uri:
            return
        self._bg_uri = uri
        if self._bg_movie is not None:
            try:
                self._bg_movie.stop()
                self._bg_movie.deleteLater()
            except Exception:
                pass
            self._bg_movie = None
        if self._bg_buffer is not None:
            try:
                self._bg_buffer.close()
            except Exception:
                pass
            self._bg_buffer = None
        self._bg_bytes = None
        self._bg_pixmap = None
        if not uri or "," not in uri:
            return
        try:
            import base64
            header, b64 = uri.split(",", 1)
            raw = base64.b64decode(b64)
            if "image/gif" in header.lower():
                self._bg_bytes = QByteArray(raw)
                self._bg_buffer = QBuffer(self._bg_bytes, self)
                self._bg_buffer.open(QIODevice.ReadOnly)
                movie = QMovie(self._bg_buffer, b"gif", self)
                if movie.isValid():
                    movie.frameChanged.connect(self._on_gif_frame)
                    movie.start()
                    self._bg_movie = movie
                    return
            pm = QPixmap()
            if pm.loadFromData(raw):
                self._bg_pixmap = pm
        except Exception:
            log.debug("tab background media decode failed", exc_info=True)

    def _on_gif_frame(self, _frame: int) -> None:
        for btn in self._tab_buttons.values():
            btn.update()

    def set_accent(self, accent: str, tab_style: dict | None = None) -> None:
        """Re-skin the strip to the dashboard's accent and tab style."""
        accent = str(accent or self._DEFAULT_ACCENT).strip() or self._DEFAULT_ACCENT
        self._accent = accent
        if tab_style is not None:
            self._tab_style = dict(tab_style)
            self._load_bg_media(self._tab_style.get("ex_tab_image", ""))
        self.setStyleSheet(self._qss(accent))
        for btn in self._tab_buttons.values():
            btn.set_visual_config(self._accent, self._tab_style, self._current_bg_pixmap, self._preview_mode)

    def set_position(self, position: str, preview: bool = False) -> None:
        """Update horizontal alignment (left/center/right) and preview visibility."""
        pos = str(position or "top-left").strip().lower()
        if pos == "top":
            pos = "top-left"
        elif pos == "bottom":
            pos = "bottom-left"
        hpos = pos.split("-", 1)[1] if "-" in pos else "left"
        if hpos not in ("left", "center", "right"):
            hpos = "left"
        changed = (hpos != self._hpos) or (bool(preview) != self._preview_mode)
        self._hpos = hpos
        self._preview_mode = bool(preview)
        if changed:
            self.set_pages(self._pages, self._active_pid)

    def _clear(self) -> None:
        """Clear the widget."""
        while self._row.count():
            item = self._row.takeAt(0)
            w = item.widget()
            if w is not None and w is not self._add:
                self._group.removeButton(w)
                w.setParent(None)
                w.deleteLater()
        self._tab_buttons = {}

    def set_pages(self, pages: list, active: str) -> None:
        """Rebuild the strip from the [{id, name}] list."""
        self._pages = list(pages or [])
        self._active_pid = str(active or "")
        self._clear()
        if self._hpos in ("center", "right"):
            self._row.addStretch(1)
        for page in self._pages:
            pid = str(page.get("id"))
            btn = _ResizableTabButton(self)
            raw_name = page.get("name")
            btn_text = str(raw_name) if (raw_name is not None and str(raw_name) != "") else pid
            btn.setText(btn_text)
            btn.setChecked(pid == self._active_pid)
            btn.setToolTip(
                "Double-click to rename | right-click for page actions | "
                "drag bottom-right corner to resize")
            btn.set_visual_config(self._accent, self._tab_style, self._current_bg_pixmap, self._preview_mode)
            btn.clicked.connect(lambda _checked=False, p=pid: self.page_selected.emit(p))
            btn.resized.connect(self.tab_resized.emit)
            btn.installEventFilter(self)
            self._group.addButton(btn)
            self._tab_buttons[pid] = btn
            self._row.addWidget(btn)
        self._add.setVisible(not self._preview_mode)
        if not self._preview_mode:
            self._row.addWidget(self._add)
        if self._hpos in ("left", "center"):
            self._row.addStretch(1)

    def eventFilter(self, obj, event):  # noqa: N802
        from PySide6.QtCore import QEvent
        if event.type() == QEvent.Type.MouseButtonDblClick:
            pid = next((p for p, b in self._tab_buttons.items() if b is obj), None)
            if pid:
                self.page_renamed.emit(pid)
                return True
        return super().eventFilter(obj, event)

    def _on_context_menu(self, pos) -> None:
        widget = self.childAt(pos)
        pid = next((p for p, b in self._tab_buttons.items() if b is widget), None)
        if pid is None:
            return
        menu = QMenu(self)
        act_rename = menu.addAction("Rename…")
        act_dup = menu.addAction("Copy this page as a new page")
        act_delete = menu.addAction("Delete page")
        act_delete.setEnabled(len(self._pages) > 1)
        chosen = menu.exec(self.mapToGlobal(pos))
        if chosen is act_rename:
            self.page_renamed.emit(pid)
        elif chosen is act_dup:
            self.page_duplicated.emit(pid)
        elif chosen is act_delete:
            self.page_deleted.emit(pid)
