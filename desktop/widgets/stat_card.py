"""desktop/widgets/stat_card.py -- Fluid responsive summary stat card for the Home page.

Shows the metric label cleanly at top-left, a prominent tabular metric value
below, and a full-height high-resolution icon aligned cleanly on the right so
cards distribute evenly across FHD / QHD / 4K logical workspaces as well as
compact layouts.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout

from desktop.widgets.icon_registry import get_pixmap, resolve_icon_path


class StatCard(QFrame):
    """A fluid summary stat card: label + large value + full-height right icon."""

    def __init__(
        self,
        icon: str | QPixmap | QIcon,
        value: int,
        label: str,
        *,
        tooltip: str = "",
        parent=None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.setObjectName("stat_card")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._compact = False
        self._icon_spec = icon
        self._has_pixmap_icon = False
        self._build_ui(icon, value, label)
        if tooltip:
            self.setToolTip(tooltip)
        self.setAccessibleName(label)

    def _build_ui(self, icon: str | QPixmap | QIcon, value: int, label: str) -> None:
        """Build ui."""
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(18, 14, 16, 14)
        self._layout.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(6)

        self.lbl_label = QLabel(label)
        self.lbl_label.setProperty("class", "statLabel")
        self.lbl_label.setWordWrap(True)
        text_col.addWidget(self.lbl_label)

        self.lbl_value = QLabel(f"{value:,}")
        self.lbl_value.setProperty("class", "statValue")
        text_col.addWidget(self.lbl_value)
        text_col.addStretch(1)

        self._layout.addLayout(text_col, 1)

        self.lbl_icon = QLabel()
        self.lbl_icon.setObjectName("stat_icon_badge")
        self.lbl_icon.setAlignment(Qt.AlignCenter)
        self._apply_icon(icon, size=64)
        self._layout.addWidget(self.lbl_icon, 0, Qt.AlignVCenter | Qt.AlignRight)

        self.setMinimumWidth(180)
        self.setMinimumHeight(96)

    def _apply_icon(self, icon: str | QPixmap | QIcon, size: int) -> None:
        """Apply icon."""
        pm: QPixmap | None = None
        if isinstance(icon, QPixmap) and not icon.isNull():
            pm = icon
        elif isinstance(icon, QIcon) and not icon.isNull():
            pm = icon.pixmap(size * 2, size * 2)
        elif isinstance(icon, str) and resolve_icon_path(icon) is not None:
            pm = get_pixmap(icon, size)

        if pm is not None and not pm.isNull():
            self._has_pixmap_icon = True
            self.lbl_icon.setPixmap(pm)
            self.lbl_icon.setScaledContents(True)
            self.lbl_icon.setFixedSize(size, size)
            self.lbl_icon.setStyleSheet(
                "padding: 0px; border-radius: 10px; background: transparent;"
            )
        else:
            self._has_pixmap_icon = False
            self.lbl_icon.setScaledContents(False)
            self.lbl_icon.setText(str(icon or ""))

    def set_value(self, value: int) -> None:
        """Set value."""
        self.lbl_value.setText(f"{value:,}")
        self.setAccessibleDescription(f"{self.lbl_label.text()}: {value:,}")

    def set_compact(self, compact: bool) -> None:
        """Adjust internal density smoothly between compact and wide modes."""
        flag = bool(compact)
        if flag == self._compact:
            return
        self._compact = flag
        if flag:
            self._layout.setContentsMargins(12, 10, 12, 10)
            self._layout.setSpacing(8)
            self.setMinimumHeight(78)
            if self._has_pixmap_icon:
                self._apply_icon(self._icon_spec, size=50)
        else:
            self._layout.setContentsMargins(18, 14, 16, 14)
            self._layout.setSpacing(12)
            self.setMinimumHeight(96)
            if self._has_pixmap_icon:
                self._apply_icon(self._icon_spec, size=64)
