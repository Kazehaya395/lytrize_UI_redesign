"""desktop.widgets -- Reusable Qt widgets for the Lytrize desktop app."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator


@contextmanager
def block_signals(*widgets: Any) -> Iterator[None]:
    """Temporarily block Qt signals on *widgets*, restoring prior state in ``finally``."""
    saved: list[tuple[Any, bool]] = []
    for w in widgets:
        if w is None:
            continue
        try:
            prev = bool(w.signalsBlocked())
            w.blockSignals(True)
            saved.append((w, prev))
        except Exception:
            continue
    try:
        yield
    finally:
        for w, prev in reversed(saved):
            try:
                w.blockSignals(prev)
            except Exception:
                pass
