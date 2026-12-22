"""desktop/widgets/wheel_navigator.py -- Smooth mouse-wheel step navigation for QListWidget.

Allows users to hover over a vertical navigation list (MainWindow sidebar or
Visual Lab analysis list) and scroll the mouse wheel to step up/down through
pages or analysis types cleanly, without high-DPI trackpads skipping multiple
entries at once.
"""

from __future__ import annotations

import time
from typing import Callable, Optional


class WheelStepAccumulator:
    """Pure-Python wheel delta accumulator with direction-reset & cooldown.

    Separated from Qt so wheel-stepping semantics can be unit-tested headlessly.
    """

    def __init__(
        self,
        *,
        step_threshold: int = 120,
        cooldown_sec: float = 0.09,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._threshold = max(1, int(step_threshold))
        self._cooldown = max(0.0, float(cooldown_sec))
        self._clock = clock or time.monotonic
        self._accum = 0
        self._last_step_ts = -1e9

    def feed(self, delta_y: int) -> int:
        """Feed a Qt ``angleDelta().y()`` value and return ``-1``, ``0``, or ``+1``.

        Positive ``delta_y`` (wheel up) moves to the previous item (``-1``).
        Negative ``delta_y`` (wheel down) moves to the next item (``+1``).
        """
        if delta_y == 0:
            return 0
        # Reset accumulated remainder on direction reversal so changes feel crisp
        if (self._accum > 0 and delta_y < 0) or (self._accum < 0 and delta_y > 0):
            self._accum = 0
        self._accum += int(delta_y)
        if abs(self._accum) < self._threshold:
            return 0
        now = self._clock()
        if (now - self._last_step_ts) < self._cooldown:
            # Clamp accumulator so rapid trackpad inertia cannot queue multi-jumps
            self._accum = 0
            return 0
        step = -1 if self._accum > 0 else 1
        self._accum = 0
        self._last_step_ts = now
        return step

    @staticmethod
    def next_row(current_row: int, step: int, count: int) -> int:
        """Compute clamped target row in ``[0, count - 1]``."""
        if count <= 0:
            return -1
        if current_row < 0:
            return 0 if step >= 0 else count - 1
        return max(0, min(count - 1, current_row + step))


try:
    from PySide6.QtCore import QEvent, QObject, Qt
    from PySide6.QtWidgets import QListWidget

    class WheelStepNavigator(QObject):
        """Event filter that turns mouse-wheel notches on a ``QListWidget`` into row steps."""

        def __init__(
            self,
            list_widget: QListWidget,
            *,
            step_threshold: int = 120,
            cooldown_sec: float = 0.09,
            parent: Optional[QObject] = None,
        ) -> None:
            super().__init__(parent or list_widget)
            self._list = list_widget
            self._acc = WheelStepAccumulator(
                step_threshold=step_threshold,
                cooldown_sec=cooldown_sec,
            )
            self._list.viewport().installEventFilter(self)
            self._list.installEventFilter(self)

        def eventFilter(self, obj: QObject, event: QEvent) -> bool:
            if event.type() != QEvent.Type.Wheel:
                return False
            # Let Ctrl+Wheel or horizontal-only scroll pass through untouched
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                return False
            delta_y = event.angleDelta().y()
            if delta_y == 0:
                return False
            count = self._list.count()
            if count <= 1:
                return False

            step = self._acc.feed(delta_y)
            if step == 0:
                event.accept()
                return True

            cur = self._list.currentRow()
            target = self._acc.next_row(cur, step, count)
            # Skip disabled items if any exist
            while 0 <= target < count:
                it = self._list.item(target)
                if it is not None and (it.flags() & Qt.ItemFlag.ItemIsEnabled):
                    break
                nxt = target + step
                if nxt < 0 or nxt >= count:
                    target = cur
                    break
                target = nxt

            if target != cur and 0 <= target < count:
                self._list.setCurrentRow(target)
                it = self._list.item(target)
                if it is not None:
                    self._list.scrollToItem(it)
            event.accept()
            return True

    def attach_wheel_step_navigation(
        list_widget: QListWidget,
        *,
        step_threshold: int = 120,
        cooldown_sec: float = 0.09,
    ) -> WheelStepNavigator:
        """Install and return a ``WheelStepNavigator`` bound to *list_widget*."""
        nav = WheelStepNavigator(
            list_widget,
            step_threshold=step_threshold,
            cooldown_sec=cooldown_sec,
            parent=list_widget,
        )
        list_widget._wheel_step_navigator = nav  # keep strong reference on widget
        return nav

except ImportError:
    WheelStepNavigator = None  # type: ignore[assignment,misc]
    attach_wheel_step_navigation = None  # type: ignore[assignment]
