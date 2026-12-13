"""desktop/widgets/responsive_layout.py -- Logical-width responsive breakpoint controller.

Monitors a container's device-independent logical ``QSize`` (Qt 6 handles OS
DPI scaling in logical coordinates natively) and emits ``mode_changed`` or
``density_changed`` only when a threshold boundary is crossed.
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QSize, Signal


class ResponsiveMode:
    """Named layout modes driven by available logical content width."""

    COMPACT = "compact"
    STANDARD = "standard"
    WIDE = "wide"
    ULTRA_WIDE = "ultra_wide"


class HeightDensity:
    """Vertical compactness hint so short screens keep key content above the fold."""

    TIGHT = "tight"
    COMFORTABLE = "comfortable"


COMPACT_MAX_WIDTH = 899
STANDARD_MAX_WIDTH = 1299
WIDE_MAX_WIDTH = 1699
TIGHT_MAX_HEIGHT = 640


def mode_for_width(logical_width: int) -> str:
    """Classify available logical width (px) into a responsive layout mode."""
    w = max(0, int(logical_width))
    if w <= COMPACT_MAX_WIDTH:
        return ResponsiveMode.COMPACT
    if w <= STANDARD_MAX_WIDTH:
        return ResponsiveMode.STANDARD
    if w <= WIDE_MAX_WIDTH:
        return ResponsiveMode.WIDE
    return ResponsiveMode.ULTRA_WIDE


def density_for_height(logical_height: int) -> str:
    """Classify available logical height (px) into vertical density."""
    h = max(0, int(logical_height))
    return HeightDensity.TIGHT if 0 < h <= TIGHT_MAX_HEIGHT else HeightDensity.COMFORTABLE


class ResponsiveController(QObject):
    """Emits responsive mode / density transitions only when thresholds are crossed."""

    mode_changed = Signal(str)
    density_changed = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._mode: str = ResponsiveMode.STANDARD
        self._density: str = HeightDensity.COMFORTABLE

    @property
    def mode(self) -> str:
        """Perform mode."""
        return self._mode

    @property
    def density(self) -> str:
        """Perform density."""
        return self._density

    def update_for_size(self, size: QSize) -> tuple[bool, bool]:
        """Evaluate *size* (logical px) and emit signals only on state change."""
        if not size.isValid() or size.width() <= 0:
            return False, False
        new_mode = mode_for_width(size.width())
        new_density = density_for_height(size.height())
        changed_mode = new_mode != self._mode
        changed_density = new_density != self._density
        if changed_mode:
            self._mode = new_mode
            self.mode_changed.emit(new_mode)
        if changed_density:
            self._density = new_density
            self.density_changed.emit(new_density)
        return changed_mode, changed_density
