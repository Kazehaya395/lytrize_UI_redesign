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
        self._accent: str = "#3d8ca8"
        self._pixmap_provider = None
        self._preview_mode: bool = False
        self._seg_pos: str = "single"
        self._hovered: bool = False
        self._dragging: bool = False
        self._drag_origin = None
        self._drag_start_size = None

    def set_visual_config(self, accent: str, tab_style: dict, pixmap_provider,
                          preview: bool = False, seg_pos: str = "single") -> None:
        self._accent = str(accent or "#3d8ca8").strip() or "#3d8ca8"
        self._tab_style = dict(tab_style or {})
        self._pixmap_provider = pixmap_provider
        self._preview_mode = bool(preview)
        self._seg_pos = str(seg_pos or "single")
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
        style_kind = str(ts.get("ex_tab_style") or "pills").lower()
        is_segmented = (style_kind == "segmented")
        if is_segmented:
            rect = QRectF(0.0, 1.0, max(1.0, float(self.width())), max(1.0, float(self.height()) - 2.0))
        else:
            rect = QRectF(1.0, 1.0, max(1.0, self.width() - 2.0), max(1.0, self.height() - 2.0))
        radius = 0.0 if style_kind == "underline" else min(10.0, rect.height() / 2.0)

        def _segmented_path(r: QRectF, rad: float, pos: str) -> QPainterPath:
            sp = QPainterPath()
            if pos == "single" or rad <= 0.0:
                sp.addRoundedRect(r, rad, rad)
                return sp
            left_round = pos == "first"
            right_round = pos == "last"
            l, t, ri, b = r.left(), r.top(), r.right(), r.bottom()
            d = min(rad, r.height() / 2.0, r.width() / 2.0)
            if left_round:
                sp.moveTo(l + d, t)
            else:
                sp.moveTo(l, t)
            if right_round:
                sp.lineTo(ri - d, t)
                sp.quadTo(ri, t, ri, t + d)
                sp.lineTo(ri, b - d)
                sp.quadTo(ri, b, ri - d, b)
            else:
                sp.lineTo(ri, t)
                sp.lineTo(ri, b)
            if left_round:
                sp.lineTo(l + d, b)
                sp.quadTo(l, b, l, b - d)
                sp.lineTo(l, t + d)
                sp.quadTo(l, t, l + d, t)
            else:
                sp.lineTo(l, b)
                sp.closeSubpath()
            sp.closeSubpath()
            return sp

        path = QPainterPath()
        if is_segmented:
            path = _segmented_path(rect, min(8.0, rect.height() / 2.0), self._seg_pos)
        elif radius > 0:
            path.addRoundedRect(rect, radius, radius)
        else:
            path.addRect(rect)

        accent_hex = str(ts.get("ex_tab_active_bg") or self._accent or "#3d8ca8").strip() or "#3d8ca8"
        accent_col = QColor(accent_hex)
        if not accent_col.isValid():
            accent_col = QColor("#3d8ca8")

        bar_is_light = self.palette().window().color().lightness() > 140
        pixmap = self._pixmap_provider() if callable(self._pixmap_provider) else None
        has_img = pixmap is not None and not pixmap.isNull()

        # 1. Always paint base surface fill so translucent background images/GIFs
        # sit ON TOP of the theme surface instead of floating over empty space.
        if self.isChecked() and style_kind != "underline":
            fill_col = QColor(str(ts.get("ex_tab_active_bg") or "").strip())
            if fill_col.isValid():
                p.fillPath(path, fill_col)
            else:
                p.fillPath(path, accent_col)
        elif is_segmented:
            track_col = QColor(15, 23, 42, 16) if bar_is_light else QColor(255, 255, 255, 18)
            p.fillPath(path, track_col)
            if self._hovered:
                hov = QColor(accent_col)
                hov.setAlpha(34)
                p.fillPath(path, hov)
        elif self._hovered:
            hov = QColor(accent_col)
            hov.setAlpha(28)
            p.fillPath(path, hov)
        elif has_img:
            base_col = QColor(255, 255, 255, 170) if bar_is_light else QColor(15, 23, 42, 185)
            p.fillPath(path, base_col)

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

        # 3. Border / divider / underline highlight
        if style_kind == "underline":
            if self.isChecked():
                p.setPen(QPen(accent_col, 2.5))
                p.drawLine(int(rect.left()), int(rect.bottom()), int(rect.right()), int(rect.bottom()))
        elif is_segmented:
            bd = QColor(128, 128, 128, 115) if not self.isChecked() else accent_col
            p.setPen(QPen(bd, 1.8 if self.isChecked() else 1.0))
            p.drawPath(path)
            if self._seg_pos in ("middle", "last") and not self.isChecked():
                div = QColor(128, 128, 128, 120)
                p.setPen(QPen(div, 1.0))
                p.drawLine(int(rect.left()), int(rect.top() + 5), int(rect.left()), int(rect.bottom() - 5))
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
                bg_col = QColor(raw_active_bg) if raw_active_bg else accent_col
                # Always evaluate effective surface lightness (base fill sits behind any translucent image).
                is_light_surface = (
                    (style_kind == "underline" and bar_is_light)
                    or (style_kind != "underline" and bg_col.isValid() and bg_col.lightness() > 155)
                )
                if not tc.isValid():
                    tc = accent_col if (style_kind == "underline" and is_light_surface and accent_col.lightness() < 190) else (QColor("#0f172a") if is_light_surface else QColor("#ffffff"))
                elif is_light_surface and tc.lightness() > 195:
                    tc = accent_col if (style_kind == "underline" and accent_col.lightness() < 190) else QColor("#0f172a")
                elif (not is_light_surface) and tc.lightness() < 80:
                    tc = accent_col if (style_kind == "underline" and accent_col.lightness() > 80) else QColor("#f8fafc")
            else:
                tc = QColor(str(ts.get("ex_tab_text") or "").strip())
                if tc.isValid() and bar_is_light and tc.lightness() > 195:
                    tc = QColor("#1e293b")
                elif tc.isValid() and (not bar_is_light) and tc.lightness() < 75:
                    tc = QColor("#e2e8f0")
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

    _DEFAULT_ACCENT = "#3d8ca8"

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
        # Bounded per-URI LRU media cache so each page tab button holds its own image/GIF
        # without leaking QMovie/QPixmap buffers across theme/background switches.
        self._max_media_cache: int = 16
        self._media_cache: dict[str, dict] = {}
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
        self._page_themes: dict[str, dict] = {}

    def _active_media_uris(self) -> set[str]:
        uris: set[str] = set()
        base_img = str(self._tab_style.get("ex_tab_image") or "").strip()
        if base_img:
            uris.add(base_img)
        for pt in self._page_themes.values():
            if isinstance(pt, dict):
                img = str(pt.get("ex_tab_image") or "").strip()
                if img:
                    uris.add(img)
        return uris

    def _evict_media_cache(self) -> None:
        if len(self._media_cache) <= self._max_media_cache:
            return
        active = self._active_media_uris()
        for key in list(self._media_cache.keys()):
            if len(self._media_cache) <= self._max_media_cache:
                break
            if key in active:
                continue
            old = self._media_cache.pop(key, None)
            if isinstance(old, dict):
                mv = old.get("movie")
                if mv is not None:
                    try:
                        mv.stop()
                        mv.deleteLater()
                    except Exception:
                        pass
                buf = old.get("buffer")
                if buf is not None:
                    try:
                        buf.close()
                        buf.deleteLater()
                    except Exception:
                        pass

    def _ensure_bg_media(self, uri: str) -> Optional[dict]:
        uri = str(uri or "").strip()
        if not uri or "," not in uri:
            return None
        cached = self._media_cache.get(uri)
        if cached is not None:
            self._media_cache[uri] = self._media_cache.pop(uri)
            return cached
        entry: dict = {"pixmap": None, "movie": None, "buffer": None, "bytes": None}
        try:
            import base64
            header, b64 = uri.split(",", 1)
            raw = base64.b64decode(b64)
            if "image/gif" in header.lower():
                qbytes = QByteArray(raw)
                qbuf = QBuffer(qbytes, self)
                qbuf.open(QIODevice.ReadOnly)
                movie = QMovie(qbuf, b"gif", self)
                if movie.isValid():
                    movie.frameChanged.connect(lambda _f, u=uri: self._on_gif_frame(_f, u))
                    if self.isVisible():
                        movie.start()
                    else:
                        movie.start()
                        movie.setPaused(True)
                    entry["bytes"] = qbytes
                    entry["buffer"] = qbuf
                    entry["movie"] = movie
                    self._media_cache[uri] = entry
                    self._evict_media_cache()
                    return entry
            pm = QPixmap()
            if pm.loadFromData(raw):
                entry["pixmap"] = pm
        except Exception:
            log.debug("tab background media decode failed", exc_info=True)
        self._media_cache[uri] = entry
        self._evict_media_cache()
        return entry

    def _pixmap_provider_for(self, uri: str):
        clean_uri = str(uri or "").strip()
        if not clean_uri:
            return lambda: None
        self._ensure_bg_media(clean_uri)
        def _provide() -> Optional[QPixmap]:
            entry = self._media_cache.get(clean_uri)
            if not entry:
                return None
            mv = entry.get("movie")
            if mv is not None:
                pm = mv.currentPixmap()
                if not pm.isNull():
                    return pm
            return entry.get("pixmap")
        return _provide

    def _load_bg_media(self, uri: str) -> None:
        self._ensure_bg_media(uri)

    def _on_gif_frame(self, _frame: int, source_uri: Optional[str] = None) -> None:
        if not self.isVisible():
            return
        for pid, btn in self._tab_buttons.items():
            if source_uri is not None:
                _acc, bstyle = self._button_config_for(pid)
                if str(bstyle.get("ex_tab_image") or "").strip() != source_uri:
                    continue
            btn.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        for entry in self._media_cache.values():
            mv = entry.get("movie") if isinstance(entry, dict) else None
            if mv is not None:
                try:
                    mv.setPaused(True)
                except Exception:
                    pass
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        for entry in self._media_cache.values():
            mv = entry.get("movie") if isinstance(entry, dict) else None
            if mv is not None:
                try:
                    mv.setPaused(False)
                except Exception:
                    pass
        super().showEvent(event)

    def _button_config_for(self, pid: str) -> tuple[str, dict]:
        """Resolve (accent, tab_style) for a specific page tab button."""
        pt = self._page_themes.get(str(pid))
        if not isinstance(pt, dict) or not pt:
            return self._accent, self._tab_style
        btn_accent = str(pt.get("ex_accent") or "").strip() or self._accent
        btn_style = dict(self._tab_style)
        for k in ("ex_tab_text", "ex_tab_active_text", "ex_tab_active_bg", "ex_tab_image_opacity"):
            val = pt.get(k)
            if val is not None and (not isinstance(val, str) or val.strip() != ""):
                btn_style[k] = val
        # Respect explicit per-page image value (including "" when cleared on that page)
        # so buttons never accidentally share another page's background image.
        for k in ("ex_tab_image", "ex_tab_image_name"):
            if k in pt:
                btn_style[k] = "" if pt.get(k) is None else str(pt.get(k))
        return btn_accent, btn_style

    def set_page_themes(self, page_themes: dict | None) -> None:
        """Supply per-page theme dicts so each tab button follows its own page theme."""
        cleaned: dict[str, dict] = {}
        if isinstance(page_themes, dict):
            for pid, blob in page_themes.items():
                if isinstance(blob, dict):
                    cleaned[str(pid)] = dict(blob)
        self._page_themes = cleaned
        n_pages = len(self._pages)
        order = [str(pg.get("id")) for pg in self._pages]
        for pid, btn in self._tab_buttons.items():
            btn_accent, btn_style = self._button_config_for(pid)
            idx = order.index(pid) if pid in order else 0
            seg_pos = "single" if n_pages <= 1 else ("first" if idx == 0 else ("last" if idx == n_pages - 1 else "middle"))
            btn.set_visual_config(btn_accent, btn_style, self._pixmap_provider_for(btn_style.get('ex_tab_image', '')), self._preview_mode, seg_pos=seg_pos)

    def set_accent(self, accent: str, tab_style: dict | None = None,
                   page_themes: dict | None = None) -> None:
        """Re-skin the strip to the dashboard's accent and tab style."""
        accent = str(accent or self._DEFAULT_ACCENT).strip() or self._DEFAULT_ACCENT
        self._accent = accent
        if tab_style is not None:
            self._tab_style = dict(tab_style)
            self._load_bg_media(self._tab_style.get("ex_tab_image", ""))
        if page_themes is not None:
            self._page_themes = {
                str(pid): dict(blob)
                for pid, blob in page_themes.items()
                if isinstance(blob, dict)
            }
        style_kind = str(self._tab_style.get("ex_tab_style") or "pills").lower()
        self._row.setSpacing(0 if style_kind == "segmented" else 6)
        self.setStyleSheet(self._qss(accent))
        n_pages = len(self._pages)
        order = [str(pg.get("id")) for pg in self._pages]
        for pid, btn in self._tab_buttons.items():
            btn_accent, btn_style = self._button_config_for(pid)
            idx = order.index(pid) if pid in order else 0
            seg_pos = "single" if n_pages <= 1 else ("first" if idx == 0 else ("last" if idx == n_pages - 1 else "middle"))
            btn.set_visual_config(btn_accent, btn_style, self._pixmap_provider_for(btn_style.get('ex_tab_image', '')), self._preview_mode, seg_pos=seg_pos)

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
        style_kind = str(self._tab_style.get("ex_tab_style") or "pills").lower()
        self._row.setSpacing(0 if style_kind == "segmented" else 6)
        if self._hpos in ("center", "right"):
            self._row.addStretch(1)
        n_pages = len(self._pages)
        for idx, page in enumerate(self._pages):
            pid = str(page.get("id"))
            btn = _ResizableTabButton(self)
            raw_name = page.get("name")
            btn_text = str(raw_name) if (raw_name is not None and str(raw_name) != "") else pid
            btn.setText(btn_text)
            btn.setChecked(pid == self._active_pid)
            btn.setToolTip(
                "Double-click to rename | right-click for page actions | "
                "drag bottom-right corner to resize")
            btn_accent, btn_style = self._button_config_for(pid)
            seg_pos = "single" if n_pages <= 1 else ("first" if idx == 0 else ("last" if idx == n_pages - 1 else "middle"))
            btn.set_visual_config(btn_accent, btn_style, self._pixmap_provider_for(btn_style.get('ex_tab_image', '')), self._preview_mode, seg_pos=seg_pos)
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
