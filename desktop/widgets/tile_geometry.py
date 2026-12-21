"""desktop/widgets/tile_geometry.py -- placement maths for dashboard cards.

A thin re-export of :mod:`modules.canvas_geometry`. The maths used to live here,
in ``desktop``, and the HTML writer grew its own copy. That is exactly how the
live canvas and the exported file end up disagreeing about the same session: a
clamp added to one is a clamp missing from the other, and the user sees a card
placed one way on the board and another way in the file. There is now one
implementation, in ``backend``, imported by both.

The functions stay pure (no Qt, no widgets) so the arrangement model remains
testable without a display -- which matters, because a QWebEngineView cannot be
constructed headlessly and the canvas widget itself therefore cannot be unit
tested.

See ``backend/modules/canvas_geometry.py`` for the units and the rules.
"""

from __future__ import annotations

import sys
from pathlib import Path

# The backend package is imported as top-level ``modules.*`` throughout this
# codebase (that is how export.py, export_service.py and the page reach it), so
# reach it the same way instead of assuming the repo root is on sys.path.
_BACKEND_PATH = Path(__file__).resolve().parents[2] / "backend"
# In a frozen build the backend dir does not exist on disk (its modules are in
# the PYZ archive); inserting it would only add a dead entry to sys.path.
if _BACKEND_PATH.exists():
    _BACKEND = str(_BACKEND_PATH)
    if _BACKEND not in sys.path:
        sys.path.insert(0, _BACKEND)

from modules.canvas_geometry import (  # noqa: E402,F401
    DEFAULT_H,
    DEFAULT_TITLE_H,
    DEFAULT_W,
    GAP_FRAC,
    GAP_PX,
    KPI_DEFAULT_H,
    KPI_MIN_H,
    KPI_MIN_W,
    MIN_H,
    MIN_W,
    SLICER_DEFAULT_W,
    SLICER_MIN_H,
    STORY_MIN_H,
    TITLE_MIN_H,
    TITLE_UID,
    auto_place,
    best_fit_kpi_size,
    best_fit_slicer_size,
    best_fit_title_size,
    canvas_height,
    clamp,
    clamp_all,
    ensure_title_band,
    from_grid,
    is_grid_shaped,
    min_h_for_uid,
    min_w_for_uid,
    overlaps,
    tidy,
    tidy_dashboard,
    title_band_height,
    visual_order,
)
