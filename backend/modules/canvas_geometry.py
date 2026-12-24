"""backend/modules/canvas_geometry.py -- free-form placement maths for the canvas.

The dashboard canvas is a WINDOW MANAGER, not a spreadsheet: a card can be put
anywhere and made any size, including on top of its neighbour. That rules out
CSS grid as the placement model -- a grid cell is the smallest thing a card can
be, so "drag it slightly left" has no meaning and the handle springs back.

Units
-----
========  ==================================  ==========================
field     meaning                             why not pixels
========  ==================================  ==========================
``x``     fraction of the canvas WIDTH (0-1)  a report is read at many
``w``     fraction of the canvas WIDTH (0-1)  window widths; fractions
``y``     pixels from the canvas top          keep the proportions the
``h``     pixels                              user chose, forever
========  ==================================  ==========================

Horizontal position is therefore RESPONSIVE (narrow the window and cards keep
their relative widths) while vertical position is ABSOLUTE (a card is exactly
as tall as the user made it, because a chart's height is not something to scale
with the viewport). The canvas itself is as tall as its lowest card.

This module is the single AUTHORITY for what a placement is allowed to be. The
page's JavaScript overlay only PROPOSES one (it measures live pixels and
reports where a card was dropped); whatever comes back is clamped here before it
is stored or exported. That split is deliberate: the page knows where the
pixels are, this knows what is legal.

It lives in ``backend`` rather than ``desktop`` so the HTML writer and the
PySide page import the SAME functions. When they each had their own copy, a
clamp added to one was a clamp missing from the other -- and the canvas and the
exported file disagreed about the same session. Pure functions, no Qt, so the
whole arrangement model is testable without a display (which matters: a
QWebEngineView cannot be constructed headlessly, so the canvas widget itself
cannot be unit tested).
"""

from __future__ import annotations

from typing import Iterable, Optional

# A card smaller than this is a mistake, not a design: the grip and the four
# resize handles stop fitting inside it and the chart has no room to draw.
MIN_W = 0.12
MIN_H = 120.0

TITLE_MIN_H = 24.0

# Floor for SLICER cards. Compact controls (dropdown, search, slider, top_n)
# only need a single control row; clamping them back up to MIN_H (120px)
# snapped user-resized slicer cards back to 120px on every add/remove. Keep in
# sync with SLICER_MIN_H in ``report_editor``'s clampGeom.
SLICER_MIN_H = 56.0
STORY_MIN_H = 32.0
STORY_MIN_W = 0.03

# Floor for KPI cards. A KPI is a label and a number -- 3-4 lines of text, ~55px
# of real content -- so clamping it to the CHART floor (MIN_H, 120px) left more
# than half the card as empty space above and below the value. That is the
# centred, with dead bands top and bottom. Exactly the mistake TITLE_MIN_H
# exists to prevent, one card type later.
#
# 76px is MEASURED, not guessed: at the default type sizes the label is 16px and
# the value 39px, the card's own padding is 8px top and bottom, and the border is
# 2px -- 71px of real content. 64px clipped it (measured -9px of overflow), so
# the floor sits just above the content plus the resize-handle band.
# Keep in sync with KPI_MIN_H in ``report_editor``'s clampGeom.
#
# 66px = a 13px label line box (16) + a 32px value line box (38) + 2 x 5px
# padding a side; that padding is now 5px, and a floor left at 76 would simply
# hold the difference open as dead space -- which is precisely what the batch
# 21 padding report was about.
# Minimum resize floor for KPI cards so compact KPIs (small font / minimal
# padding) can squeeze tightly around their text. Newly placed KPI cards still
# start at KPI_DEFAULT_H (66px) so default typography renders cleanly without
# clipping while remaining freely resizable down to KPI_MIN_H / KPI_MIN_W.
KPI_DEFAULT_H = 66.0
KPI_MIN_H = 32.0
KPI_MIN_W = 0.04

# What a card gets when it has never been placed. Half the canvas wide reads as
# a deliberate two-up board rather than one lonely full-bleed chart.
DEFAULT_W = 0.5
DEFAULT_H = 400.0

SLICER_DEFAULT_W = 0.24

# The report heading is a CARD on the free canvas, exactly like a chart or a
# KPI, so it carries its own key in the arrangement rather than living outside
# it. Reserved-looking because no chart can ever be handed this id.
TITLE_UID = "__title__"

# Default height of the title band, in pixels. Derived from the report's own
# title size (px) with room for the metadata line, so a 72pt heading is not
# clipped by a band sized for 28pt. See ``title_band_height``.
DEFAULT_TITLE_H = 96.0


def title_band_height(title_size, show_meta: bool = True) -> float:
    """A title band tall enough for *title_size* px -- heading only.

    Not a constant: the heading is a CARD now, and a card with a fixed height
    crops a heading the user has made larger -- the same failure a fixed chart
    height had before the canvas became free.

    ``show_meta`` is kept in the signature for callers, but no longer adds
    height: the timestamp moved to the extreme bottom edge of the dashboard,
    so the title card never reserves room for it.
    """
    size = max(8.0, _num(title_size, 28.0))
    # Include card vertical padding + border so heading text/descenders never clip.
    h = size * 1.45 + 16.0
    return round(max(TITLE_MIN_H, min(h, 400.0)), 2)


# Spacing used when REBUILDING an arrangement (tidy / first placement). While
# the user drags, no gap is enforced at all -- that is the whole point.
GAP_PX = 24.0
GAP_FRAC = 0.02

EPS = 1e-6


def _num(value, default: float) -> float:
    """Coerce to a finite float, falling back to *default*.

    Geometry arrives from three places that can all be wrong: stored session
    JSON, a drag, and a keyboard nudge. NaN is the dangerous one -- it compares
    false against everything, so a NaN slips through a naive ``min``/``max``
    clamp and reaches CSS as ``left: NaN%``, which the browser discards and the
    card vanishes.
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return float(default)
    if f != f or f in (float("inf"), float("-inf")):
        return float(default)
    return f


def clamp(g: dict, min_h: float = MIN_H, min_w: float = MIN_W) -> dict:
    """Force one placement inside the canvas, as a new dict.

    The single choke point for validation. A card can never be dragged partly
    off the right edge or shrunk to nothing, and can never sit above the canvas
    top -- both of which produce a card that is unreachable or invisible.
    """
    w = max(min_w, min(1.0, _num(g.get("w"), DEFAULT_W)))
    x = max(0.0, min(_num(g.get("x"), 0.0), 1.0 - w))
    return {
        "x": round(x, 5),
        "y": round(max(0.0, _num(g.get("y"), 0.0)), 2),
        "w": round(w, 5),
        "h": round(max(min_h, _num(g.get("h"), DEFAULT_H)), 2),
    }


def min_h_for_uid(uid: object) -> float:
    """Minimum pixel height allowed for *uid*."""
    if uid == TITLE_UID:
        return TITLE_MIN_H
    # KPI keys are bare digit indices ("0", "1") in the geometry blob, so they
    # are matched by the "kpi:" prefix the overlay uses or by being a bare
    # integer -- never by MIN_H, which is the chart floor.
    # Three spellings reach this function: "kpi:0" from the overlay, "kpi-0"
    # from the export's geometry map, and a bare "0" from the session blob.
    if isinstance(uid, str) and (uid.startswith("kpi:") or uid.startswith("kpi-")
                                 or uid.isdigit()):
        return KPI_MIN_H
    if isinstance(uid, str) and (uid.startswith("slicer:") or uid.startswith("slicer-")
                                 or uid.startswith("s_")):
        return SLICER_MIN_H
    if isinstance(uid, str) and uid.startswith("card_"):
        return STORY_MIN_H
    return MIN_H


def min_w_for_uid(uid: object) -> float:
    """Minimum fractional width allowed for *uid*."""
    if isinstance(uid, str) and (uid.startswith("kpi:") or uid.startswith("kpi-")
                                 or uid.isdigit()):
        return KPI_MIN_W
    if isinstance(uid, str) and uid.startswith("card_"):
        return STORY_MIN_W
    return MIN_W


def clamp_all(geom: Optional[dict], min_h: Optional[float] = None,
              min_w: Optional[float] = None) -> dict:
    """Clamp a whole arrangement, dropping entries that are not placements."""
    out: dict = {}
    for uid, g in (geom or {}).items():
        if isinstance(g, dict):
            floor_h = min_h if min_h is not None else min_h_for_uid(uid)
            floor_w = min_w if min_w is not None else min_w_for_uid(uid)
            out[uid] = clamp(g, min_h=floor_h, min_w=floor_w)
    return out


def visual_order(geom: dict) -> list:
    """uids in top-to-bottom, left-to-right order.

    This is what export walks and what the reorder buttons act on. After
    free-form placement the *visual* order is no longer the insertion order, so
    anything meaning "the card above this one" has to read this rather than
    dict order. y is compared exactly -- two cards dropped on the same row are
    then ordered by x, which is the tie-break the eye already applies.
    """
    return sorted(geom, key=lambda u: (geom[u]["y"], geom[u]["x"], str(u)))


def canvas_height(geom: Optional[dict], pad: float = 0.0) -> float:
    """Height the canvas needs to show every card in *geom*.

    Absolute positioning takes the cards out of flow, so the container has to be
    told how tall it is or everything below the fold is simply unreachable.
    """
    if not geom:
        return float(pad)
    return round(max(g["y"] + g["h"] for g in geom.values()) + pad, 2)


def overlaps(geom: dict) -> list:
    """Pairs of tiles whose rectangles intersect.

    Legal on a free canvas -- cards are allowed to stack, and z-order is DOM
    order -- but it is worth being able to ask, and it is what tells a "tidied"
    board apart from a tangled one.
    """
    clashes = []
    items = list(geom.items())
    for i, (uid_a, a) in enumerate(items):
        for uid_b, b in items[i + 1:]:
            if (a["x"] < b["x"] + b["w"] - EPS and b["x"] < a["x"] + a["w"] - EPS
                    and a["y"] < b["y"] + b["h"] - EPS
                    and b["y"] < a["y"] + a["h"] - EPS):
                clashes.append((uid_a, uid_b))
    return clashes


def _pack_ordered_rows(ordered_items: list[tuple[str, dict]], start_y: float = 0.0,
                       gap_px: float = GAP_PX, gap_frac: float = GAP_FRAC) -> tuple[dict, float]:
    """Pack *(uid, rect)* pairs left-to-right from *start_y*, keeping sizes."""
    out: dict = {}
    x = 0.0
    lead = 0.0
    y = float(start_y)
    row_bottom = float(start_y)
    for uid, g in ordered_items:
        if x > EPS and x - lead + g["w"] > 1.0 + EPS:
            y = row_bottom + gap_px
            x = 0.0
            lead = 0.0
        out[uid] = {"x": round(x, 5), "y": round(y, 2),
                    "w": g["w"], "h": g["h"]}
        row_bottom = max(row_bottom, y + g["h"])
        x += g["w"] + gap_frac
        lead = gap_frac
    next_y = (row_bottom + gap_px) if ordered_items else float(start_y)
    return out, next_y


def tidy(geom: dict, gap_px: float = GAP_PX, gap_frac: float = GAP_FRAC) -> dict:
    """Re-flow every tile into a clean board, keeping the current visual order.

    The escape hatch for a canvas that has been dragged into a tangle, and the
    only layout control left once the column count went away. It is a genuine
    RE-FLOW rather than a snap-to-grid: each card keeps the width and height
    the user gave it, cards are packed left to right and wrapped at the canvas
    edge, and a row's height is set by its tallest card. So a deliberately large
    card survives "tidy" instead of being quietly shrunk back to a cell.
    """
    clean = clamp_all(geom)
    ordered = [(uid, clean[uid]) for uid in visual_order(clean)]
    out, _ = _pack_ordered_rows(ordered, 0.0, gap_px=gap_px, gap_frac=gap_frac)
    return out




def best_fit_title_size(
    title_text: str = "",
    title_size: float = 28.0,
    ref_canvas_w: float = 1100.0,
) -> tuple[float, float]:
    """Return content-fit ``(w_frac, h_px)`` for a title card."""
    est_size = max(8.0, _num(title_size, 28.0))
    h_px = title_band_height(est_size, False)
    clean_text = str(title_text or "").strip()
    if not clean_text:
        return 1.0, h_px
    est_px = len(clean_text) * est_size * 0.60 + 52.0
    w_frac = max(0.18, min(1.0, round(est_px / max(320.0, ref_canvas_w), 4)))
    return w_frac, h_px


def best_fit_kpi_size(
    label: str = "",
    value_text: str = "",
    has_sparkline: bool = False,
    ref_canvas_w: float = 1100.0,
) -> tuple[float, float]:
    """Return content-fit ``(w_frac, h_px)`` for a KPI card."""
    lbl_px = len(str(label or "").strip()) * 7.8
    val_px = len(str(value_text or "").strip()) * 14.0
    min_px = 176.0 if has_sparkline else 124.0
    est_px = max(lbl_px, val_px, min_px) + 40.0
    w_frac = max(0.10, min(0.34, round(est_px / max(320.0, ref_canvas_w), 4)))
    h_px = 108.0 if has_sparkline else 72.0
    return w_frac, h_px


def best_fit_slicer_size(
    widget: str = "list",
    label: str = "",
    options: Optional[Iterable[str]] = None,
    ref_canvas_w: float = 1100.0,
) -> tuple[float, float]:
    """Return content-fit ``(w_frac, h_px)`` for a slicer card."""
    kind = str(widget or "list").strip().lower()
    lbl_len = len(str(label or "").strip())
    opts = [str(o).strip() for o in (options or []) if str(o).strip()]
    max_opt_len = max((len(o) for o in opts), default=12)
    ref_w = max(320.0, ref_canvas_w)

    if kind == "date_range":
        # Two <input type="date"> boxes plus arrow separator side-by-side (no wrap/scrollbar).
        w_frac = max(0.27, min(0.34, round(max(lbl_len * 8.0 + 32.0, 297.0) / ref_w, 4)))
        return w_frac, 84.0
    if kind == "slider":
        w_frac = max(0.20, min(0.28, round(max(lbl_len * 8.0 + 32.0, 224.0) / ref_w, 4)))
        return w_frac, 98.0
    if kind == "search":
        w_frac = max(0.16, min(0.26, round(max(lbl_len * 8.0 + 32.0, 185.0) / ref_w, 4)))
        return w_frac, 78.0
    if kind == "top_n":
        w_frac = max(0.15, min(0.24, round(max(lbl_len * 8.0 + 32.0, 168.0) / ref_w, 4)))
        return w_frac, 78.0
    if kind == "dropdown":
        est_px = max(lbl_len * 8.0, max_opt_len * 7.5 + 38.0, 120.0) + 32.0
        w_frac = max(0.13, min(0.28, round(est_px / ref_w, 4)))
        return w_frac, 78.0
    # list / checkbox / checklist / multiselect / multi
    est_px = max(lbl_len * 8.0, max_opt_len * 7.6 + 44.0, 130.0) + 32.0
    w_frac = max(0.14, min(0.28, round(est_px / ref_w, 4)))
    visible_rows = max(1, min(len(opts) if opts else 4, 5))
    h_px = max(SLICER_MIN_H, 44.0 + visible_rows * 26.0)
    return w_frac, round(h_px, 2)


def tidy_dashboard(
    *,
    title_map: Optional[dict] = None,
    kpi_map: Optional[dict] = None,
    slicer_map: Optional[dict] = None,
    chart_map: Optional[dict] = None,
    story_map: Optional[dict] = None,
    stamp_map: Optional[dict] = None,
    gap_px: float = GAP_PX,
    gap_frac: float = GAP_FRAC,
    fit_sizes: bool = False,
    title_h: Optional[float] = None,
    title_text: Optional[str] = None,
    title_size: Optional[float] = None,
    slicer_widgets: Optional[dict] = None,
    kpi_specs: Optional[dict] = None,
    slicer_specs: Optional[dict] = None,
) -> dict:
    """Re-flow a single page's board in structured bands:

    1. Header band (title card + optional timestamp card).
    2. Top control/summary strip: KPI cards and Slicer cards tiled neatly side by side.
    3. Main content band: Chart cards and Story cards packed cleanly below.

    When ``fit_sizes=True`` (used by the UI's Tidy Layout action), Title, KPI,
    and Slicer cards are also tightened to best-fit dimensions for their card
    type and slicer widget kind while leaving Chart and Story sizes untouched.
    """
    out: dict = {}
    y_cursor = 0.0

    # Band 1: Title & optional Timestamp header
    clean_title = clamp_all(title_map, min_h=TITLE_MIN_H) if title_map else {}
    clean_stamp = clamp_all(stamp_map) if stamp_map else {}
    if fit_sizes and clean_title:
        fitted_th = (
            max(TITLE_MIN_H, _num(title_h, DEFAULT_TITLE_H))
            if title_h is not None else None
        )
        stamp_w = sum(g["w"] for g in clean_stamp.values()) if clean_stamp else 0.0
        max_tw = max(MIN_W, 1.0 - stamp_w - (gap_frac if clean_stamp else 0.0)) if clean_stamp else 1.0
        clean_t_text = str(title_text or "").strip()
        if clean_t_text:
            fit_tw, fit_th = best_fit_title_size(clean_t_text, _num(title_size, 28.0))
            target_tw = min(max_tw, fit_tw)
            if fitted_th is None:
                fitted_th = fit_th
        else:
            target_tw = max_tw
        for u, g in clean_title.items():
            clean_title[u] = clamp(
                {
                    "x": 0.0,
                    "y": g["y"],
                    "w": round(target_tw, 4),
                    "h": round(fitted_th if fitted_th is not None else g["h"], 2),
                },
                min_h=TITLE_MIN_H,
            )
    if clean_title or clean_stamp:
        header_items = (
            [(u, clean_title[u]) for u in visual_order(clean_title)]
            + [(u, clean_stamp[u]) for u in visual_order(clean_stamp)]
        )
        packed_hdr, y_cursor = _pack_ordered_rows(
            header_items, y_cursor, gap_px=gap_px, gap_frac=gap_frac)
        out.update(packed_hdr)

    # Band 2: Top strip -- KPIs first, then Slicers, packed together cleanly
    clean_kpis = clamp_all(kpi_map, min_h=KPI_MIN_H, min_w=KPI_MIN_W) if kpi_map else {}
    clean_slicers = clamp_all(slicer_map, min_h=SLICER_MIN_H) if slicer_map else {}
    if fit_sizes and clean_kpis:
        k_specs = kpi_specs or {}
        n_kpi = len(clean_kpis)
        fallback_w = round(max(KPI_MIN_W, min(0.24, (1.0 - gap_frac * max(0, n_kpi - 1)) / max(1, n_kpi))), 4)
        for u, g in clean_kpis.items():
            spec = k_specs.get(u)
            if isinstance(spec, dict):
                kw, kh = best_fit_kpi_size(
                    label=str(spec.get("label") or ""),
                    value_text=str(spec.get("value_text") or ""),
                    has_sparkline=bool(spec.get("has_sparkline")),
                )
            else:
                kw = fallback_w
                kh = max(KPI_MIN_H, min(130.0, _num(g.get("h"), KPI_DEFAULT_H)))
                if kh > 110.0:
                    kh = KPI_DEFAULT_H
            clean_kpis[u] = clamp(
                {"x": g["x"], "y": g["y"], "w": kw, "h": round(kh, 2)},
                min_h=KPI_MIN_H,
                min_w=KPI_MIN_W,
            )
    if fit_sizes and clean_slicers:
        sw_map = slicer_widgets or {}
        s_specs = slicer_specs or {}
        for u, g in clean_slicers.items():
            spec = s_specs.get(u)
            if isinstance(spec, dict):
                sw, sh = best_fit_slicer_size(
                    widget=str(spec.get("widget") or sw_map.get(u) or "list"),
                    label=str(spec.get("label") or ""),
                    options=spec.get("options"),
                )
            else:
                kind = str(sw_map.get(u, "") or "").strip().lower()
                sw, sh = best_fit_slicer_size(widget=kind)
            clean_slicers[u] = clamp(
                {"x": g["x"], "y": g["y"], "w": round(sw, 4), "h": round(sh, 2)},
                min_h=SLICER_MIN_H,
            )
    top_items = (
        [(u, clean_kpis[u]) for u in visual_order(clean_kpis)]
        + [(u, clean_slicers[u]) for u in visual_order(clean_slicers)]
    )
    if top_items:
        packed_top, y_cursor = _pack_ordered_rows(
            top_items, y_cursor, gap_px=gap_px, gap_frac=gap_frac)
        out.update(packed_top)

    # Band 3: Charts & Story Cards below the KPI/Slicer strip
    clean_charts = clamp_all(chart_map, min_h=MIN_H) if chart_map else {}
    clean_stories = clamp_all(story_map, min_h=STORY_MIN_H, min_w=STORY_MIN_W) if story_map else {}
    body_clean = {**clean_charts, **clean_stories}
    body_items = [(u, body_clean[u]) for u in visual_order(body_clean)]
    if body_items:
        packed_body, _ = _pack_ordered_rows(
            body_items, y_cursor, gap_px=gap_px, gap_frac=gap_frac)
        out.update(packed_body)

    return out


def auto_place(uids: Iterable[str], existing: Optional[dict] = None,
               gap_px: float = GAP_PX, gap_frac: float = GAP_FRAC,
               w: float = DEFAULT_W, h: float = DEFAULT_H,
               floor_px: float = 0.0,
               min_h: Optional[float] = None,
               min_w: Optional[float] = None,
               avoid_overlap: bool = True) -> dict:
    """Place *uids* that have no geometry yet, below whatever is already there.

    Scanned left-to-right then top-to-bottom, so a fresh board fills two across
    and then starts a new row instead of running every new card down the left
    edge. ``existing`` is left untouched apart from clamping -- only the missing
    ids are added -- so opening a saved session cannot reshuffle a board the
    user had already arranged.

    ``floor_px`` pushes new cards below a mark that is NOT in ``existing``. The
    dashboard needs it because charts and KPIs are auto-placed from two separate
    maps, and both maps start empty on a fresh session: each would then place its
    own first card at y=0 and the KPI row would end up underneath the chart row,
    invisible. Passing the other group's height as the floor keeps the two bands
    stacked instead of coincident.

    ``avoid_overlap`` (the default) makes each NEW card skip past anything it
    would land on. Without it a new card could be dropped straight on top of an
    existing one -- the board only stacked by group, so a new KPI could appear
    underneath a chart the user had already dragged up there, and the card was
    simply unfindable ("cards overlap, hard to find"). Only the cards being
    placed are moved: a user's deliberate overlap between two already-placed
    cards is still allowed and still round-trips through the saved session.
    """
    out = clamp_all(existing, min_h=min_h, min_w=min_w)
    missing = [u for u in uids if u not in out]
    if not missing:
        return out
    floor_w = min_w if min_w is not None else MIN_W
    w = max(floor_w, min(1.0, _num(w, DEFAULT_W)))
    floor_h = min_h if min_h is not None else MIN_H
    h = max(floor_h, _num(h, DEFAULT_H))
    floor = _num(floor_px, 0.0)
    y = canvas_height(out, gap_px) if out else floor
    if out:
        y = max(y, floor)
    x = 0.0
    lead = 0.0
    row_bottom = y
    occupied = [g for g in out.values()] if avoid_overlap else []

    def hits(candidate: dict) -> bool:
        cx, cw = candidate["x"], candidate["w"]
        cy, ch = candidate["y"], candidate["h"]
        for g in occupied:
            if (cx < g["x"] + g["w"] - EPS and g["x"] < cx + cw - EPS
                    and cy < g["y"] + g["h"] - EPS and g["y"] < cy + ch - EPS):
                return True
        return False

    for uid in missing:
        # Same gutter accounting as tidy(): a gutter sits between cards, so the
        # last card in a row is not charged for one it would never show.
        if x > EPS and x - lead + w > 1.0 + EPS:
            y = row_bottom + gap_px
            x = 0.0
            lead = 0.0
        candidate = {"x": round(x, 5), "y": round(y, 2),
                     "w": round(w, 5), "h": round(h, 2)}
        # Step down past whatever is already occupying this slot, then retry the
        # row fit at the new y. Bounded: the canvas is finite and each step
        # strictly increases y, so this terminates.
        guard = 0
        while avoid_overlap and hits(candidate) and guard < 400:
            y = max(g["y"] + g["h"] for g in occupied
                    if candidate["x"] < g["x"] + g["w"] - EPS
                    and g["x"] < candidate["x"] + candidate["w"] - EPS
                    and g["y"] + g["h"] > candidate["y"] - EPS) + gap_px
            candidate["y"] = round(y, 2)
            row_bottom = max(row_bottom, y)
            guard += 1
        out[uid] = candidate
        row_bottom = max(row_bottom, candidate["y"] + h)
        x += w + gap_frac
        lead = gap_frac
    return clamp_all(out, min_h=min_h, min_w=min_w)


def ensure_title_band(geom: Optional[dict], height: float = DEFAULT_TITLE_H,
                      gap_px: float = GAP_PX,
                      width: Optional[float] = None) -> tuple[dict, dict]:
    """Make sure the board has a title band, and return ``(geom, title)``.

    The report heading used to live in a ``.report-header`` block ABOVE the
    canvas, outside it. That made it the one thing on the board with no grip, no
    resize handles and no place in the saved arrangement -- you could drag every
    chart and every KPI and the title stayed exactly where the template put it,
    which is the "the title is not a card like the others" report.

    It is a card now, keyed :data:`TITLE_UID`, on the same canvas as everything
    else. The catch is the FIRST board this runs on: every saved arrangement
    starts its first card at y=0, which is exactly where the new title band
    lands. So on a geometry that has no title yet, the existing cards are
    shifted down by one band. Their order, widths and heights are untouched --
    only their y moves -- and it happens once, because the title is stored with
    them afterwards and this branch is then never taken again.

    Returns the (possibly shifted) arrangement and the title's own placement.
    """
    clean = clamp_all(geom)
    existing = clean.get(TITLE_UID)
    if isinstance(existing, dict):
        return clean, clamp(existing, min_h=TITLE_MIN_H)

    # TITLE_MIN_H, not MIN_H: the band is the heading's line box, and the
    # canvas-wide chart floor is exactly what made it a mostly-empty box.
    band_h = max(TITLE_MIN_H, _num(height, DEFAULT_TITLE_H))
    shift = band_h + _num(gap_px, GAP_PX)
    out: dict = {}
    for uid, g in clean.items():
        # Preserve any placement already below the title band. Saved free
        # boards created during the title migration can lack the marker while
        # carrying valid pixel coordinates; shifting every card on each load
        # made slicers and charts drift even though their geometry was sound.
        y = max(g["y"], shift)
        out[uid] = {"x": g["x"], "y": round(y, 2),
                    "w": g["w"], "h": g["h"]}
    band_w = 1.0 if width is None else max(MIN_W, min(1.0, _num(width, 1.0)))
    title = {"x": 0.0, "y": 0.0, "w": round(band_w, 4), "h": round(band_h, 2)}
    out[TITLE_UID] = title
    return clamp_all(out), title


def from_grid(geom: Optional[dict], cols: int = 2, row_h: float = DEFAULT_H,
              gap_px: float = GAP_PX) -> dict:
    """Convert a saved GRID placement into free-form units.

    Sessions saved before the free canvas store ``{x, y, w, h}`` in grid cells.
    Dropping those on the floor would silently reset every saved board to
    auto-flow, so they are converted once, on load, using the card height and
    gap of the moment. The result is an approximation -- a cell-based board has
    no single true pixel size -- but it lands every card roughly where the user
    last saw it, which is the point.
    """
    cols = max(1, int(cols))
    pitch = max(1.0, _num(row_h, DEFAULT_H) + _num(gap_px, GAP_PX))
    out: dict = {}
    for uid, g in (geom or {}).items():
        if not isinstance(g, dict):
            continue
        x = max(0, int(_num(g.get("x"), 0)))
        y = max(0, int(_num(g.get("y"), 0)))
        w = max(1, int(_num(g.get("w"), 1)))
        h = max(1, int(_num(g.get("h"), 1)))
        x = min(x, cols - 1)
        w = min(w, cols - x)
        out[uid] = clamp({
            "x": x / cols,
            "y": y * pitch,
            "w": w / cols,
            "h": max(MIN_H, h * pitch - _num(gap_px, GAP_PX)),
        })
    return out


def is_grid_shaped(geom: Optional[dict], cols: int = 2) -> bool:
    """True when *geom* looks like saved grid cells rather than free units.

    Only used as a tie-break on load, for a blob written before the canvas
    carried a mode marker. Free ``x``/``w`` are fractions of the canvas width,
    so anything that is not a whole number of columns gives it away; grid ``x``
    is always a small integer.

    ``h`` is the deciding field. A grid cell's height is a ROW-SPAN -- a small
    integer (1, 2, ...). A free card's height is PIXELS and can never be below
    :data:`MIN_H` (120), so a full-width free chart (``w=1, x=0``) is told apart
    from a one-column grid cell purely by its height. ``y`` must be a small
    integer too: grid stores a row index, free stores pixels. Without these two
    checks a full-width free board (or any single-chart report) was misread as a
    grid blob, and ``from_grid`` then multiplied its pixel ``y``/``h`` by the row
    pitch -- which is what reset a dragged chart to a wildly wrong position.
    """
    items = [g for g in (geom or {}).values() if isinstance(g, dict)]
    if not items:
        return False
    cols = max(1, int(cols))
    # A row-span is a small count of rows; anything at/above MIN_H is pixels.
    _MAX_GRID_H = int(MIN_H)  # 120
    _MAX_GRID_Y = 4096  # row index; free y is unbounded pixels
    for g in items:
        w = _num(g.get("w"), 1.0)
        x = _num(g.get("x"), 0.0)
        h = _num(g.get("h"), 1.0)
        y = _num(g.get("y"), 0.0)
        if w != int(w) or not (1 <= w <= cols):
            return False
        if x != int(x) or not (0 <= x <= cols - 1):
            return False
        # h/y in pixels (any card, always) => free units, never a grid cell.
        if h != int(h) or not (1 <= h < _MAX_GRID_H):
            return False
        if y != int(y) or not (0 <= y <= _MAX_GRID_Y):
            return False
    return True
