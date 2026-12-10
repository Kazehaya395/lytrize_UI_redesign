"""desktop/widgets/home_hero.py -- Responsive Welcome Hero card for the Home page.

Separates welcome messaging, contextual call-to-action, and the banner artwork
from the top page title row. Dynamically switches between a spacious two-column
hero on Standard/Wide/Ultra-Wide displays and a compact/stacked arrangement on
narrow or short windows while preserving light and dark theme parity.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from desktop.widgets.banner_label import BannerLabel
from desktop.widgets.responsive_layout import HeightDensity, ResponsiveMode


class HomeHero(QFrame):
    """Dedicated responsive hero surface with headline, CTA, and scaled artwork."""

    import_clicked = Signal()

    def __init__(self, username: str, banner_path: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("home_hero")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        self._mode = ResponsiveMode.STANDARD
        self._density = HeightDensity.COMFORTABLE
        self._build_ui(username, banner_path)
        self.apply_layout_mode(self._mode, self._density)

    def _build_ui(self, username: str, banner_path: str) -> None:
        self._root = QBoxLayout(QBoxLayout.LeftToRight, self)
        self._root.setContentsMargins(24, 18, 24, 18)
        self._root.setSpacing(20)

        # -- Left: text column + CTA -----------------------------------------
        self._copy_wrap = QWidget()
        self._copy_wrap.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        copy_lay = QVBoxLayout(self._copy_wrap)
        copy_lay.setContentsMargins(0, 4, 0, 4)
        copy_lay.setSpacing(8)

        self.lbl_headline = QLabel(
            f"Welcome, {username} — your local-first analytics workspace."
        )
        self.lbl_headline.setProperty("class", "heroHeadline")
        self.lbl_headline.setWordWrap(True)
        self.lbl_headline.setMaximumWidth(560)
        copy_lay.addWidget(self.lbl_headline)

        self.lbl_subtitle = QLabel(
            "Import datasets, clean & reshape columns, explore visual analytics, "
            "and compose multi-page offline dashboards."
        )
        self.lbl_subtitle.setProperty("class", "heroSubtitle")
        self.lbl_subtitle.setWordWrap(True)
        self.lbl_subtitle.setMaximumWidth(560)
        copy_lay.addWidget(self.lbl_subtitle)

        cta_row = QHBoxLayout()
        cta_row.setContentsMargins(0, 6, 0, 0)
        cta_row.setSpacing(10)
        self.btn_import = QPushButton("📂 Import Dataset")
        self.btn_import.setProperty("kind", "primary")
        self.btn_import.setToolTip("Clear any stale state and import a CSV, Excel, or database source")
        self.btn_import.clicked.connect(self.import_clicked.emit)
        cta_row.addWidget(self.btn_import, 0, Qt.AlignLeft)
        cta_row.addStretch(1)
        copy_lay.addLayout(cta_row)
        copy_lay.addStretch(1)

        # -- Right: crisp aspect-safe illustration ---------------------------
        self.banner = BannerLabel(
            banner_path,
            fill="adapt",
            min_height=90,
            max_height=195,
            min_width=180,
        )
        self._root.addWidget(self._copy_wrap, 6, Qt.AlignVCenter)
        self._root.addWidget(self.banner, 5, Qt.AlignVCenter)

    def apply_layout_mode(self, mode: str, density: str = HeightDensity.COMFORTABLE) -> None:
        """Update hero orientation, padding, and banner height bounds cleanly."""
        self._mode = mode
        self._density = density
        tight = density == HeightDensity.TIGHT

        if mode == ResponsiveMode.COMPACT:
            self._root.setDirection(QBoxLayout.TopToBottom)
            self._root.setContentsMargins(16, 12, 16, 12)
            self._root.setSpacing(12)
            self._root.setStretch(0, 0)
            self._root.setStretch(1, 0)
            self._root.setAlignment(self.banner, Qt.AlignCenter)
            if self.banner.has_image:
                if tight:
                    self.banner.setVisible(False)
                else:
                    self.banner.setVisible(True)
                    self.banner.set_height_bounds(90, 130, min_width=160)
            else:
                self.banner.setVisible(False)
        else:
            self._root.setDirection(QBoxLayout.LeftToRight)
            self._root.setAlignment(self.banner, Qt.AlignVCenter)
            if mode == ResponsiveMode.STANDARD:
                self._root.setContentsMargins(20, 14, 20, 14)
                self._root.setSpacing(16)
                self._root.setStretch(0, 6)
                self._root.setStretch(1, 5)
                max_h = 135 if tight else 160
                min_h = 90
            elif mode == ResponsiveMode.WIDE:
                self._root.setContentsMargins(24, 18, 24, 18)
                self._root.setSpacing(22)
                self._root.setStretch(0, 6)
                self._root.setStretch(1, 5)
                max_h = 150 if tight else 195
                min_h = 100 if tight else 120
            else:  # ULTRA_WIDE
                self._root.setContentsMargins(28, 20, 28, 20)
                self._root.setSpacing(28)
                self._root.setStretch(0, 5)
                self._root.setStretch(1, 5)
                max_h = 160 if tight else 215
                min_h = 110 if tight else 135

            self.banner.setVisible(self.banner.has_image)
            if self.banner.has_image:
                self.banner.set_height_bounds(min_h, max_h, min_width=180)
