"""desktop/widgets/image_file_dialog.py -- Cross-platform image picker with live preview.

On KDE Plasma (and other Linux desktops using pip-bundled PySide6 wheels),
Qt's bundled ``platformthemes`` directory does not ship ``plasma-integration``,
so ``QT_QPA_PLATFORMTHEME=kde`` fails to load and ``QFileDialog.getOpenFileName``
silently falls back to Qt's built-in non-native dialog -- which has no image
thumbnails and no preview pane.

``pick_image_file()`` keeps the native OS file dialog on Windows (and on Linux
when a working portal theme is explicitly requested) and uses an enhanced
``QFileDialog`` with:
  - In-list cached image thumbnails via ``QFileIconProvider`` (unclipped names)
  - Ctrl+Scroll zoom on the file list to resize thumbnails (24px–160px)
  - Scroll zoom directly on the right-side Preview pane (50%–300%, double-click to reset)
  - Live animated GIF playback via ``QMovie``
  - Resolution, format, and file-size metadata
"""

from __future__ import annotations

import os
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Optional

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"})
DEFAULT_IMAGE_FILTER = "Image Files (*.png *.jpeg *.jpg *.webp *.gif *.bmp);;All Files (*)"
_MAX_THUMB_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB cap for fast thumbnail decoding
_MAX_THUMB_CACHE = 256
_THUMB_DECODE_PX = 160
_THUMB_DEFAULT_PX = 48
_THUMB_MIN_PX = 24
_THUMB_MAX_PX = 160
_THUMB_STEP_PX = 12
_PREVIEW_W = 240
_PREVIEW_H = 220
_ZOOM_MIN = 0.5
_ZOOM_MAX = 3.0
_ZOOM_STEP = 1.15


def is_previewable_image_path(path: str | Path) -> bool:
    """Return True if *path* has a supported image file extension."""
    try:
        return Path(path).suffix.lower() in IMAGE_EXTENSIONS
    except Exception:
        return False


def format_file_size(num_bytes: int) -> str:
    """Format byte counts concisely for the preview metadata label."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def clamp_thumb_size(size_px: int, delta_steps: int = 0) -> int:
    """Clamp thumbnail icon size to ``[_THUMB_MIN_PX, _THUMB_MAX_PX]``."""
    return max(_THUMB_MIN_PX, min(_THUMB_MAX_PX, int(size_px) + int(delta_steps) * _THUMB_STEP_PX))


def clamp_preview_zoom(current_zoom: float, delta_y: int) -> float:
    """Scale preview zoom factor smoothly on scroll wheel delta."""
    if delta_y == 0:
        return float(current_zoom)
    factor = _ZOOM_STEP if delta_y > 0 else (1.0 / _ZOOM_STEP)
    return max(_ZOOM_MIN, min(_ZOOM_MAX, round(float(current_zoom) * factor, 3)))


def should_use_preview_dialog(
    platform_name: Optional[str] = None,
    platform_theme: Optional[str] = None,
) -> bool:
    """Return True when Lytrize should show its preview-enabled image dialog.

    Windows keeps its native Explorer dialog (which already renders thumbnails
    and previews). On Linux, pip-installed PySide6 cannot load KDE Plasma's
    native ``kde`` theme plugin and silently falls back to Qt's bare dialog
    with zero image previews, so we enable the built-in preview dialog by
    default unless the user explicitly opted into ``xdgdesktopportal``.
    """
    plat = (sys.platform if platform_name is None else platform_name).lower()
    if not plat.startswith("linux"):
        return False
    theme_env = (
        os.environ.get("QT_QPA_PLATFORMTHEME", "")
        if platform_theme is None
        else platform_theme
    ).strip().lower()
    if theme_env == "xdgdesktopportal":
        return False
    return True


def _load_scaled_image(path: str, max_w: int, max_h: int):
    """Decode an image with EXIF auto-transform and bounded memory usage."""
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QImageReader

    reader = QImageReader(path)
    reader.setAutoTransform(True)
    orig = reader.size()
    if orig.isValid() and orig.width() > 0 and orig.height() > 0:
        if orig.width() > max_w or orig.height() > max_h:
            scaled = orig.scaled(QSize(max_w, max_h), _aspect_keep())
            reader.setScaledSize(scaled)
    img = reader.read()
    return img, orig


def _aspect_keep():
    from PySide6.QtCore import Qt
    return Qt.AspectRatioMode.KeepAspectRatio


def _make_preview_dialog_class():
    """Build Qt classes lazily so pure helpers stay importable headless."""
    from PySide6.QtCore import QEvent, QFileInfo, QSize, Qt
    from PySide6.QtGui import QIcon, QMovie, QPixmap
    from PySide6.QtWidgets import (
        QFileDialog,
        QFileIconProvider,
        QFrame,
        QLabel,
        QListView,
        QScrollArea,
        QTreeView,
        QVBoxLayout,
        QWidget,
    )

    class _ImageThumbnailProvider(QFileIconProvider):
        """Cached thumbnail icon provider for image files inside QFileDialog."""

        def __init__(self) -> None:
            super().__init__()
            self._cache: OrderedDict[tuple[str, int, int], QIcon] = OrderedDict()

        def icon(self, arg):  # type: ignore[override]
            if isinstance(arg, QFileInfo) and arg.isFile():
                fpath = arg.absoluteFilePath()
                if is_previewable_image_path(fpath) and arg.size() <= _MAX_THUMB_FILE_BYTES:
                    mtime_ms = int(arg.lastModified().toMSecsSinceEpoch())
                    key = (fpath, mtime_ms, int(arg.size()))
                    cached = self._cache.get(key)
                    if cached is not None:
                        self._cache.move_to_end(key)
                        return cached
                    try:
                        img, _orig = _load_scaled_image(fpath, _THUMB_DECODE_PX, _THUMB_DECODE_PX)
                        if not img.isNull():
                            pm = QPixmap.fromImage(img)
                            if not pm.isNull():
                                ico = QIcon(pm)
                                self._cache[key] = ico
                                if len(self._cache) > _MAX_THUMB_CACHE:
                                    self._cache.popitem(last=False)
                                return ico
                    except Exception:
                        pass
            return super().icon(arg)

    class ImagePreviewFileDialog(QFileDialog):
        """Non-native QFileDialog with cached image thumbnails and zoomable live preview."""

        def __init__(
            self,
            parent: Optional[QWidget] = None,
            caption: str = "Choose Image",
            directory: str = "",
            file_filter: str = DEFAULT_IMAGE_FILTER,
        ) -> None:
            super().__init__(parent, caption, directory or str(Path.home()), file_filter)
            self.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            self.setFileMode(QFileDialog.FileMode.ExistingFile)
            self.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
            self._thumb_provider = _ImageThumbnailProvider()
            self.setIconProvider(self._thumb_provider)
            self._movie: Optional[QMovie] = None
            self._thumb_size = _THUMB_DEFAULT_PX
            self._preview_zoom = 1.0
            self._current_preview_path = ""
            self._current_meta_base: list[str] = []
            self._current_base_pixmap: Optional[QPixmap] = None
            self._current_gif_base_size: Optional[QSize] = None

            self._list_view = self.findChild(QListView, "listView")
            self._tree_view = self.findChild(QTreeView, "treeView")
            self._apply_list_thumb_size(self._thumb_size)
            if self._list_view is not None:
                self._list_view.viewport().installEventFilter(self)
            if self._tree_view is not None:
                self._tree_view.viewport().installEventFilter(self)

            # Build right-side live preview panel
            panel = QFrame(self)
            panel.setObjectName("image_preview_panel")
            panel.setMinimumWidth(_PREVIEW_W + 24)
            panel.setMaximumWidth(_PREVIEW_W + 64)
            panel_lay = QVBoxLayout(panel)
            panel_lay.setContentsMargins(10, 10, 10, 10)
            panel_lay.setSpacing(6)

            hdr = QLabel("Preview", panel)
            hdr.setStyleSheet("font-weight: 600; font-size: 12px;")
            panel_lay.addWidget(hdr)

            self._preview_scroll = QScrollArea(panel)
            self._preview_scroll.setFixedSize(_PREVIEW_W, _PREVIEW_H)
            self._preview_scroll.setWidgetResizable(False)
            self._preview_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._preview_scroll.setStyleSheet(
                "QScrollArea { border: 1px solid rgba(128, 128, 128, 0.35); "
                "border-radius: 6px; background: rgba(128, 128, 128, 0.08); }"
            )
            self._preview_scroll.viewport().installEventFilter(self)

            self._preview_lbl = QLabel("Select an image\nto preview", self._preview_scroll)
            self._preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._preview_lbl.setFixedSize(_PREVIEW_W - 4, _PREVIEW_H - 4)
            self._preview_lbl.setWordWrap(True)
            self._preview_lbl.setStyleSheet("border: none; background: transparent; font-size: 11px;")
            self._preview_lbl.installEventFilter(self)
            self._preview_scroll.setWidget(self._preview_lbl)
            panel_lay.addWidget(self._preview_scroll, 0, Qt.AlignmentFlag.AlignHCenter)

            self._meta_lbl = QLabel("", panel)
            self._meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._meta_lbl.setWordWrap(True)
            self._meta_lbl.setStyleSheet("font-size: 11px; color: palette(dark);")
            panel_lay.addWidget(self._meta_lbl)

            hint_lbl = QLabel("Scroll preview to zoom · Ctrl+Scroll list", panel)
            hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hint_lbl.setWordWrap(True)
            hint_lbl.setStyleSheet("font-size: 10px; color: palette(dark); opacity: 0.75;")
            panel_lay.addWidget(hint_lbl)
            panel_lay.addStretch(1)

            lay = self.layout()
            if lay is not None and hasattr(lay, "addWidget"):
                try:
                    lay.addWidget(panel, 1, 3, max(1, lay.rowCount() - 2), 1)
                except TypeError:
                    lay.addWidget(panel)

            self.resize(960, 560)
            self.currentChanged.connect(self._update_preview)

        def _apply_list_thumb_size(self, size_px: int) -> None:
            """Apply thumbnail icon size without clipping file or folder names in List View."""
            self._thumb_size = max(_THUMB_MIN_PX, min(_THUMB_MAX_PX, int(size_px)))
            if self._list_view is not None:
                self._list_view.setIconSize(QSize(self._thumb_size, self._thumb_size))
                # Do NOT set a cramped fixed gridSize in ListMode (text sits beside the icon
                # and would clip to "..." / "resi..."). Let Qt size rows to full filenames.
                self._list_view.setGridSize(QSize())
                self._list_view.setSpacing(4)
                self._list_view.setWordWrap(False)
                self._list_view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
                self._list_view.doItemsLayout()
            if self._tree_view is not None:
                tree_sz = max(20, min(64, int(round(self._thumb_size * 0.55))))
                self._tree_view.setIconSize(QSize(tree_sz, tree_sz))

        def _refresh_meta_label(self) -> None:
            parts = list(self._current_meta_base)
            if parts and abs(self._preview_zoom - 1.0) >= 0.01:
                parts.append(f"Zoom: {int(round(self._preview_zoom * 100))}%")
            self._meta_lbl.setText("\n".join(parts))

        def _apply_preview_zoom(self) -> None:
            box_w = _PREVIEW_W - 8
            box_h = _PREVIEW_H - 8
            if self._movie is not None and self._current_gif_base_size is not None:
                w = max(24, int(round(self._current_gif_base_size.width() * self._preview_zoom)))
                h = max(24, int(round(self._current_gif_base_size.height() * self._preview_zoom)))
                self._movie.setScaledSize(QSize(w, h))
                self._preview_lbl.setFixedSize(max(box_w, w), max(box_h, h))
                self._refresh_meta_label()
                return
            if self._current_base_pixmap is not None and not self._current_base_pixmap.isNull():
                base_sz = self._current_base_pixmap.size()
                if abs(self._preview_zoom - 1.0) < 0.01:
                    scaled = self._current_base_pixmap.scaled(
                        QSize(box_w, box_h),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    self._preview_lbl.setPixmap(scaled)
                    self._preview_lbl.setFixedSize(box_w + 4, box_h + 4)
                else:
                    fit_sz = base_sz.scaled(QSize(box_w, box_h), Qt.AspectRatioMode.KeepAspectRatio)
                    target_w = max(24, int(round(fit_sz.width() * self._preview_zoom)))
                    target_h = max(24, int(round(fit_sz.height() * self._preview_zoom)))
                    scaled = self._current_base_pixmap.scaled(
                        QSize(target_w, target_h),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    self._preview_lbl.setPixmap(scaled)
                    self._preview_lbl.setFixedSize(max(box_w + 4, scaled.width() + 4), max(box_h + 4, scaled.height() + 4))
                self._refresh_meta_label()

        def eventFilter(self, watched, event):  # type: ignore[override]
            etype = event.type()
            if etype == QEvent.Type.Wheel:
                delta_y = event.angleDelta().y()
                if delta_y != 0:
                    # Wheel directly on the preview pane zooms the preview image
                    if watched in (self._preview_scroll.viewport(), self._preview_lbl):
                        if self._current_base_pixmap is not None or self._movie is not None:
                            self._preview_zoom = clamp_preview_zoom(self._preview_zoom, delta_y)
                            self._apply_preview_zoom()
                            event.accept()
                            return True
                    # Ctrl+Wheel on the file list or detail tree resizes thumbnails
                    mods = event.modifiers()
                    if (mods & Qt.KeyboardModifier.ControlModifier) and watched in (
                        self._list_view.viewport() if self._list_view is not None else None,
                        self._tree_view.viewport() if self._tree_view is not None else None,
                    ):
                        step = 1 if delta_y > 0 else -1
                        self._apply_list_thumb_size(clamp_thumb_size(self._thumb_size, step))
                        event.accept()
                        return True
            elif etype == QEvent.Type.MouseButtonDblClick and watched is self._preview_lbl:
                if abs(self._preview_zoom - 1.0) >= 0.01:
                    self._preview_zoom = 1.0
                    self._apply_preview_zoom()
                    event.accept()
                    return True
            return super().eventFilter(watched, event)

        def _stop_movie(self) -> None:
            if self._movie is not None:
                try:
                    self._movie.stop()
                    self._movie.deleteLater()
                except Exception:
                    pass
                self._movie = None
            self._current_gif_base_size = None

        def _update_preview(self, path: str) -> None:
            self._stop_movie()
            self._current_preview_path = path or ""
            self._current_base_pixmap = None
            self._preview_zoom = 1.0

            if not path or not os.path.isfile(path) or not is_previewable_image_path(path):
                self._current_meta_base = []
                self._preview_lbl.setFixedSize(_PREVIEW_W - 4, _PREVIEW_H - 4)
                self._preview_lbl.setPixmap(QPixmap())
                self._preview_lbl.setText("Select an image\nto preview")
                self._meta_lbl.setText("")
                return

            p = Path(path)
            try:
                size_bytes = p.stat().st_size
            except OSError:
                size_bytes = 0

            ext = p.suffix.lower()
            meta_parts = [p.name, format_file_size(size_bytes)]

            if ext == ".gif":
                movie = QMovie(path, parent=self)
                if movie.isValid():
                    movie.jumpToFrame(0)
                    rect = movie.frameRect()
                    if rect.isValid() and rect.width() > 0 and rect.height() > 0:
                        fit_sz = rect.size().scaled(
                            QSize(_PREVIEW_W - 8, _PREVIEW_H - 8),
                            Qt.AspectRatioMode.KeepAspectRatio,
                        )
                        self._current_gif_base_size = fit_sz
                        movie.setScaledSize(fit_sz)
                        meta_parts.insert(1, f"{rect.width()} × {rect.height()} px · GIF")
                    self._current_meta_base = meta_parts
                    self._movie = movie
                    self._preview_lbl.setFixedSize(_PREVIEW_W - 4, _PREVIEW_H - 4)
                    self._preview_lbl.setText("")
                    self._preview_lbl.setMovie(movie)
                    movie.start()
                    self._refresh_meta_label()
                    return
                movie.deleteLater()

            try:
                # Decode at up to 3x preview box so scroll zoom stays crisp
                img, orig = _load_scaled_image(path, _PREVIEW_W * 3, _PREVIEW_H * 3)
                if not img.isNull():
                    self._current_base_pixmap = QPixmap.fromImage(img)
                    if orig.isValid() and orig.width() > 0 and orig.height() > 0:
                        meta_parts.insert(
                            1,
                            f"{orig.width()} × {orig.height()} px · {ext.lstrip('.').upper()}",
                        )
                    self._current_meta_base = meta_parts
                    self._preview_lbl.setText("")
                    self._apply_preview_zoom()
                    return
            except Exception:
                pass

            self._current_meta_base = meta_parts
            self._preview_lbl.setFixedSize(_PREVIEW_W - 4, _PREVIEW_H - 4)
            self._preview_lbl.setPixmap(QPixmap())
            self._preview_lbl.setText("Preview unavailable")
            self._refresh_meta_label()

        def done(self, result: int) -> None:
            self._stop_movie()
            super().done(result)

    return ImagePreviewFileDialog


def pick_image_file(
    parent=None,
    title: str = "Choose Image",
    start_dir: str = "",
    file_filter: str = DEFAULT_IMAGE_FILTER,
) -> str:
    """Open an image file picker with previews on Linux and native dialog on Windows."""
    if should_use_preview_dialog():
        dlg_cls = _make_preview_dialog_class()
        dlg = dlg_cls(parent, title, start_dir or str(Path.home()), file_filter)
        if dlg.exec():
            selected = dlg.selectedFiles()
            return str(selected[0]) if selected else ""
        return ""

    from PySide6.QtWidgets import QFileDialog

    path, _ = QFileDialog.getOpenFileName(
        parent,
        title,
        start_dir or str(Path.home()),
        file_filter,
    )
    return str(path or "")
