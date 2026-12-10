"""desktop/widgets/stat_card.py -- Fluid responsive summary stat card for the Home page.

Shows the metric label cleanly at top-left, a prominent tabular metric value
below, and a themed icon badge aligned cleanly on the right so cards distribute
evenly across FHD / QHD / 4K logical workspaces as well as compact layouts.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout


class StatCard(QFrame):
    """A fluid summary stat card: label + large value + themed icon badge."""

    def __init__(
        self,
        icon: str,
        value: int,
        label: str,
        *,
        tooltip: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("stat_card")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._compact = False
        self._build_ui(icon, value, label)
        if tooltip:
            self.setToolTip(tooltip)
        self.setAccessibleName(label)

    def _build_ui(self, icon: str, value: int, label: str) -> None:
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(18, 14, 18, 14)
        self._layout.setSpacing(6)

        self.lbl_label = QLabel(label)
        self.lbl_label.setProperty("class", "statLabel")
        self.lbl_label.setWordWrap(True)
        self._layout.addWidget(self.lbl_label)

        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(10)

        self.lbl_value = QLabel(f"{value:,}")
        self.lbl_value.setProperty("class", "statValue")
        bottom_row.addWidget(self.lbl_value, 1, Qt.AlignVCenter | Qt.AlignLeft)

        self.lbl_icon = QLabel(icon)
        self.lbl_icon.setObjectName("stat_icon_badge")
        self.lbl_icon.setAlignment(Qt.AlignCenter)
        bottom_row.addWidget(self.lbl_icon, 0, Qt.AlignVCenter | Qt.AlignRight)

        self._layout.addLayout(bottom_row)

        self.setMinimumWidth(170)
        self.setMinimumHeight(82)

    def set_value(self, value: int) -> None:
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
            self._layout.setSpacing(4)
            self.setMinimumHeight(70)
        else:
            self._layout.setContentsMargins(18, 14, 18, 14)
            self._layout.setSpacing(6)
            self.setMinimumHeight(82)
