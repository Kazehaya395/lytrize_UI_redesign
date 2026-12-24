"""modules/report_editor.py -- the in-app editing overlay for the report HTML.

The dashboard's live canvas is the exported report document itself, loaded in a
QWebEngineView. There is no second rendering to keep in sync with the file, so
editing affordances have to live INSIDE that document -- as an overlay that
Preview mode simply switches off.

Design
------
* Everything is scoped to ``body.ly-editing``. Preview removes that one class,
  which hides all the chrome without re-rendering a pixel of the report. Edit and
  Preview are therefore guaranteed to be the same document.
* Geometry is a PROPOSE-then-validate split: JavaScript proposes a placement,
  Python clamps and stores it. A drag never round-trips to regenerate anything
  -- during the gesture only a CSS ghost outline moves, and the report is
  regenerated exactly once, on release.
* This module is a plain string library on purpose. The CSS and JS are full of
  braces, so keeping them out of the report's f-string template means none of it
  has to be brace-doubled or ``%``-escaped.

The saved HTML file is written with the overlay OFF, so it contains none of this.
"""

from __future__ import annotations

import json as _json

# Region markers: JS between these is grid-only and is STRIPPED from the free
# bundle. Kept as named constants so the strip and the markers cannot drift.
GRID_BEGIN = "/*__GRID_BEGIN__*/"
GRID_END = "/*__GRID_END__*/"


EDITOR_CSS = """
/* Only cards in a GRID get position:relative -- the grip, the selection ring and
   the overlay chrome is absolutely positioned inside the card, which needs a
   positioned ancestor. A card on the free canvas is ALREADY absolutely
   positioned by its placement; forcing relative on it here would silently drop
   its left/top and collapse the whole board to the top-left corner. Hence the
   .ly-grid-editing qualifier, applied by the script in free mode. */
.ly-editing.ly-grid-editing .chart-card,
.ly-editing.ly-grid-editing .kpi-card,
.ly-editing.ly-grid-editing .slicer-card,
.ly-editing.ly-grid-editing .title-card,
.ly-editing.ly-grid-editing .story-card { position: relative; }
.ly-editing .grid, .ly-editing .ly-canvas { position: relative; }

/* On the free canvas the whole card is a drag handle. A window manager lets you
   grab a window anywhere, not only on a 26px title strip -- and on a dashboard
   the plot fills the card, so there is no strip to grab. The card body itself
   moves. The title card is included: it is a card like any other, so it moves
   and resizes like any other. */
.ly-editing.ly-free .chart-card,
.ly-editing.ly-free .kpi-card,
.ly-editing.ly-free .slicer-card,
.ly-editing.ly-free .title-card,
.ly-editing.ly-free .timestamp-card,
.ly-editing.ly-free .story-card { cursor: grab; }
.ly-editing.ly-free .chart-card[data-chart-type="map_plot"] .chart,
.ly-editing.ly-free .chart-card.ly-map-card .chart,
.ly-editing.ly-free .ly-gl-canvas-wrap,
.ly-editing.ly-free .maplibregl-map,
.ly-editing.ly-free .lytrize-map-3d { cursor: default; user-select: none; -webkit-user-select: none; }
.ly-editing.ly-grid-editing .ly-grip { cursor: grab; }

/* A dashed cell outline shows the snap target BEFORE the drop, so a drag is a
   decision rather than a guess. */
.ly-ghost { position: absolute; pointer-events: none; display: none;
  border: 2px dashed __ACCENT__; border-radius: 8px;
  background: __ACCENT__22; z-index: 950; }
.ly-ghost.on { display: block; }

/* Selection outline sits on the card so it draws above the plot. */
.ly-sel { position: absolute; inset: 0; pointer-events: none; display: none;
  border: 2px solid __ACCENT__; border-radius: inherit; z-index: 30; }
.ly-selected > .ly-sel { display: block; }
/* The card the user is working on comes to the FOREGROUND. Without this a
   card under another one could be selected but not seen: the selection
   outline was drawn, the card itself stayed behind, and the only way to reach
   it was to drag the other card away first. Both the card and its tile are
   lifted because a chart's plot can extend past its own tile box.
   `!important` is required: the per-tile inline z-index is the baseline this
   has to beat, and 900 sits above every baseline (visual order) and below the
   transient chrome. */
.ly-focus-card, .ly-focus-tile { z-index: 900 !important; }
/* A card that was just ADDED. The board auto-places new tiles where they
   will not overlap, which for a busy board is often under something else or
   off at the edge -- and it looks exactly like every other card, so the user
   has to hunt for the thing they just created. For a few seconds the new card
   is outlined in the accent, haloed, and lifted above its neighbours, so it
   can be seen and picked up. */
@keyframes ly-new-arrival {
  0%   { box-shadow: 0 0 0 0 __ACCENT__99, 0 0 0 0 __ACCENT__00; }
  35%  { box-shadow: 0 0 0 3px __ACCENT__, 0 0 22px 6px __GLOW_STRONG__; }
  100% { box-shadow: 0 0 0 2px __ACCENT__, 0 0 0 0 __ACCENT__00; }
}
/* Layer order while a card is revealing, highest first:
     85  the card itself (a chart-card paints its plot here)
     75  its tile            -- above selection (30) and drag handles (35)
     40  ghost / working     -- the editor's own transient chrome
   A tile alone was NOT enough: a chart's plot can reach past its tile and stay
   under the neighbouring card, which is exactly how a just-added KPI vanished
   behind a chart. */
.ly-new { z-index: 75 !important; animation: ly-new-arrival 1.1s ease-out 2; }
.chart-card.ly-new-inner { z-index: 85 !important; }
.ly-new > .ly-sel {
  display: block;
  inset: 0;
  border-style: dashed;
}
.ly-new::after {
  content: 'just added';
  /* The tag sits INSIDE the top edge, not above it: a .tile is
     `overflow: hidden`, so a badge hung outside was clipped to a sliver and
     the whole point -- being able to read it -- was lost. */
  position: absolute;
  top: 3px; left: 8px;
  z-index: 31;
  padding: 1px 7px;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: .04em;
  text-transform: uppercase;
  border-radius: 8px;
  background: __ACCENT__;
  color: #fff;
  pointer-events: none;
  white-space: nowrap;
}
/* While a card is being dragged or resized the border goes hot: a bright
   outline plus an expanding accent glow, so an in-progress gesture reads as
   alive. The class lives only for the duration of the gesture. */
.ly-working { z-index: 40; will-change: left, top, width, height; }
@keyframes ly-glow-pulse {
  0%, 100% { box-shadow: 0 0 0 2px __ACCENT__,
             0 0 14px 2px __GLOW_SOFT__, inset 0 0 10px __GLOW_INNER__; }
  50%      { box-shadow: 0 0 0 2px __ACCENT__,
             0 0 22px 6px __GLOW_STRONG__, inset 0 0 14px __GLOW_INNER2__; }
}
.ly-working > .ly-sel {
  display: block;
  border-color: __ACCENT__;
  box-shadow: 0 0 0 2px __ACCENT__, 0 0 16px 3px __GLOW_SOFT__;
  animation: ly-glow-pulse 1.1s ease-in-out infinite;
}
/* Overlap warning: while a drag or resize would push the card onto another
   card, the whole affordance (border + glow + ghost) goes red instead of the
   theme accent -- the same red a "destructive" action uses. The class lives
   only for the duration of the gesture; the resting border is untouched. */
.ly-ghost.ly-overlap { border-color: __OVERLAP__; background: #ef444422; }
@keyframes ly-glow-overlap {
  0%, 100% { box-shadow: 0 0 0 2px __OVERLAP__,
             0 0 14px 2px __OVERLAP_SOFT__, inset 0 0 10px __OVERLAP_INNER__; }
  50%      { box-shadow: 0 0 0 2px __OVERLAP__,
             0 0 22px 6px __OVERLAP_STRONG__, inset 0 0 14px __OVERLAP_INNER2__; }
}
.ly-working.ly-overlap > .ly-sel {
  display: block;
  border-color: __OVERLAP__;
  box-shadow: 0 0 0 2px __OVERLAP__, 0 0 16px 3px __OVERLAP_SOFT__;
  animation: ly-glow-overlap 1.1s ease-in-out infinite;
}

/* Dragging and resizing carry NO persistent chrome. The whole card is a
   move handle on the free canvas, and a thin invisible zone along every edge
   and corner resizes it (see the overlay script). The only affordance shown
   is the short accent glow (.ly-sel / .ly-working) while a card is selected
   or actively being moved or resized -- chrome that appears only during the
   operation, then goes away.

   The explicit grip square stays for grid mode only: there the plot fills the
   card and stealing pointer gestures from it was the original reason a grip
   existed. Free mode hides it -- the card body is the drag handle there. */
.ly-grip { position: absolute; top: 4px; left: 4px; width: 26px; height: 22px;
  display: none; align-items: center; justify-content: center;
  cursor: grab; background: __ACCENT__; color: #fff; font-size: 13px;
  border-radius: 5px; z-index: 35; user-select: none; line-height: 1; }
.ly-editing.ly-grid-editing .ly-grip { display: flex; }
.ly-editing.ly-free .chart-card.ly-map-card > .ly-grip,
.ly-editing.ly-free .chart-card[data-chart-type="map_plot"] > .ly-grip {
  display: flex; opacity: 0; transition: opacity .15s ease;
}
.ly-editing.ly-free .chart-card.ly-map-card:hover > .ly-grip,
.ly-editing.ly-free .chart-card.ly-map-card.ly-selected > .ly-grip,
.ly-editing.ly-free .chart-card[data-chart-type="map_plot"]:hover > .ly-grip,
.ly-editing.ly-free .chart-card[data-chart-type="map_plot"].ly-selected > .ly-grip { opacity: 0.92; }
/* Hovering a resizable edge brightens the card's own border slightly, so the
   invisible resize zones can be discovered without any permanent chrome. */
.ly-editing.ly-free .chart-card:hover,
.ly-editing.ly-free .kpi-card:hover,
.ly-editing.ly-free .slicer-card:hover,
.ly-editing.ly-free .title-card:hover,
.ly-editing.ly-free .timestamp-card:hover,
.ly-editing.ly-free .story-card:hover { border-color: __ACCENT__; }

.ly-resize-se {
  position: absolute; right: 2px; bottom: 2px; width: 14px; height: 14px;
  display: none; align-items: center; justify-content: center;
  z-index: 34; cursor: nwse-resize; color: __ACCENT__;
  opacity: 0; transition: opacity .15s ease; user-select: none;
}
.ly-editing.ly-free .ly-resize-se { display: flex; }
.ly-editing.ly-free .tile:hover > .ly-resize-se,
.ly-editing.ly-free .tile.ly-selected > .ly-resize-se { opacity: 0.92; }

/* No clearance offsets are needed for persistent handles any more: the only
   overlay chrome is the hover toolbar at the top-right corner (which does not
   overlap centred content) and the gesture-time .ly-working glow. Preview
   and the saved file never carried these offsets, so editing and the export
   now agree on KPI and slicer spacing. */

/* Hover toolbar, mirroring the Qt card's on-hover action bar. */
.ly-bar { position: absolute; top: 3px; right: 3px; display: none;
  gap: 2px; z-index: 35; }
.ly-editing .ly-bar { display: flex; opacity: 0; transition: opacity 0.15s ease; }
.ly-editing .tile:hover .ly-bar, .ly-editing .tile.ly-selected .ly-bar, .ly-editing .ly-bar:hover { opacity: 1; }
/* 17px, not 22px. The bar is chrome, not content: at 22px three of them took
   more width than the KPI card's own value, and on a small filter card they
   covered the title. 17 still clears the minimum touch target for a one-glyph
   button once the 3px gaps around it are counted. */
.ly-btn { border: none; cursor: pointer; width: 22px; height: 22px;
  border-radius: 5px; background: __ACCENT__; color: #fff;
  font-size: 11px; line-height: 1; padding: 0; }
.ly-btn:hover { filter: brightness(1.15); }
/* Destructive vs. non-destructive actions on the same bar must not look
   identical. "Remove" is red and "Clear" is a neutral slate: the two used to
   be the same accent swatch with near-identical glyphs, so clearing a slicer
   and deleting it were one mis-click apart. */
.ly-btn.ly-btn-danger { background: #dc2626; }
.ly-btn.ly-btn-danger:hover { background: #ef4444; }
.ly-btn.ly-btn-clear { background: #64748b; }
.ly-btn.ly-btn-clear:hover { background: #94a3b8; }

/* A card being dragged must not also interact with the ECharts canvas. */
.ly-dragging { user-select: none; }
.ly-dragging .chart { pointer-events: none !important; }

/* The notes box becomes editable in place while editing. */
.ly-editing .notes { cursor: text; }
.ly-editing .notes:focus { outline: 2px solid __ACCENT__; }
.ly-editing .ly-selected { outline: none; }
"""


EDITOR_JS = r"""
<script src="qrc:///qtwebchannel/qwebchannel.js"></script>
<script>
/*
 * In-app dashboard editor.
 *
 * Moves and resizes the REAL report cards in the DOM. There is no second
 * rendering to keep in sync with the exported file -- that is the entire
 * reason the dashboard canvas works this way.
 *
 * Geometry is propose-then-validate: JS proposes a placement, Python clamps
 * and stores it. So a drag never regenerates anything mid-gesture; the report
 * is rebuilt exactly once, on release.
 */
(function () {
  var GAP_FALLBACK = __GAP__;
  var COLS = __COLS__;
  var MODE = '__MODE__';
  var FREE = MODE !== 'grid';
  /* Mirrors canvas_geometry.MIN_W / MIN_H. A card below this stops being
   * grabbable: the grip and the edge zones no longer fit inside it. */
  var MIN_W = 0.12, MIN_H = 120;
  /* Mirrors canvas_geometry.TITLE_MIN_H: the heading band is sized by its
   * own text, so the title card alone may be resized below the chart floor. */
  var TITLE_MIN_H = 24;
  var SLICER_MIN_H = 56;
  var STORY_MIN_H = 32;
  var STORY_MIN_W = 0.03;
  /* Mirrors canvas_geometry.KPI_MIN_H: a KPI is a label and a number, so it may
   * be resized below the CHART floor. Clamping it to MIN_H is what left a
   * 120px box around 55px of text -- dead bands above and below the value. */
  /* Mirrors canvas_geometry.KPI_MIN_H / KPI_MIN_W / KPI_DEFAULT_H. Compact
   * KPI cards (small font / minimal padding) can resize tightly to fit text. */
  var KPI_DEFAULT_H = 66;
  var KPI_MIN_H = 32;
  var KPI_MIN_W = 0.04;
  var bridge = null;

  /* The per-card height floor. One function, because the old inline ternary
   * was duplicated at the clamp site and the resize site and they drifted --
   * a KPI could be clamped to 64 on drop and to 120 mid-drag. */
  function floorFor(el) {
    if (el && uidOf(el) === '__title__') return TITLE_MIN_H;
    if (el && el.classList) {
      if (el.classList.contains('slicer-card')) return SLICER_MIN_H;
      if (el.classList.contains('kpi-card')) return KPI_MIN_H;
      if (el.classList.contains('story-card')) return STORY_MIN_H;
    }
    return MIN_H;
  }

  function minWidthFor(el) {
    if (el && el.classList) {
      if (el.classList.contains('kpi-card')) return KPI_MIN_W;
      if (el.classList.contains('story-card')) return STORY_MIN_W;
    }
    return MIN_W;
  }

  function uidOf(el) {
    if (el.dataset && el.dataset.uid) return el.dataset.uid;
    if (el.dataset && el.dataset.kpi !== undefined) return 'kpi:' + el.dataset.kpi;
    if (el.dataset && el.dataset.slicer !== undefined) return 'slicer:' + el.dataset.slicer;
    return '';
  }
  function cards() {
    /* The title card is in this list for the same reason a KPI card is: it is
       a card, so it gets the same grip, the same edge-resize zones, the same
       click-to-select and the same arrow-key nudge. Excluding it is what made
       the heading the one element on the board that could not be arranged.
       A slicer card is here for the same reason -- it is draggable and
       resizable exactly like a chart, which is the whole of the feature
       request's "same as charts, KPI and title cards". */
    return Array.prototype.slice.call(document.querySelectorAll(
      '.chart-card[data-uid], .kpi-card[data-kpi], .title-card[data-uid], ' +
      '.slicer-card[data-slicer], .timestamp-card[data-uid], .story-card[data-uid]'));
  }
  function canvasOf(el) {
    return el.closest('.ly-canvas, .grid');
  }

  function syncCanvasHeight(host) {
    if (!FREE || !host) return;
    var base = Number(host.dataset.minHeight || 0);
    if (!Number.isFinite(base) || base <= 0) base = host.offsetHeight;
    var bottom = 0;
    Array.prototype.forEach.call(host.querySelectorAll(
      '.chart-card[data-uid], .kpi-card[data-kpi], .title-card[data-uid], ' +
      '.slicer-card[data-slicer], .timestamp-card[data-uid], .story-card[data-uid]'), function (el) {
        bottom = Math.max(bottom, el.offsetTop + el.offsetHeight);
      });
    host.style.height = Math.ceil(Math.max(base, bottom + 32)) + 'px';
  }

  /* ---- free-form geometry -------------------------------------------
   * Read and write the SAME units canvas_geometry uses: x/w are fractions of
   * the canvas width, y/h are pixels. Reading them back out of the computed
   * style rather than out of a data attribute means a card that was placed by
   * the server and never touched still reports the position it actually has.
   *
   * There is deliberately NO snapping to a cell pitch here. The previous build
   * rounded every drag to the grid's column and row widths, which is why the
   * handles felt dead: a card could only ever occupy a whole cell, so dragging
   * by 30px moved it by a full column and then Python re-packed it straight
   * back. A window manager places by the pixel, and so does this.
   */
  function canvasSize(el) {
    var c = canvasOf(el);
    var r = c ? c.getBoundingClientRect() : {width: 1, height: 0};
    return {w: r.width || 1, h: r.height || 0};
  }
  function geomOf(el) {
    var cs = getComputedStyle(el);
    var c = canvasSize(el);
    var x = parseFloat(cs.left), y = parseFloat(cs.top);
    var w = parseFloat(cs.width), h = parseFloat(cs.height);
    if (isNaN(x) || isNaN(y) || isNaN(w) || isNaN(h)) {
      return {x: 0, y: 0, w: 0.5, h: MIN_H};
    }
    return {x: x / c.w, y: y, w: w / c.w, h: h};
  }
  function applyGeom(el, g) {
    el.style.left = (g.x * 100) + '%';
    el.style.top = g.y + 'px';
    el.style.width = (g.w * 100) + '%';
    el.style.height = g.h + 'px';
  }
  /* Clamp exactly as canvas_geometry.clamp does, so a card cannot be dragged
   * somewhere the page would then refuse to store. Doing it on both sides is
   * deliberate: this one keeps the drag honest while it is happening, and the
   * Python one is still the authority for what gets persisted. */
  function clampGeom(g, el) {
    var w = Math.max(minWidthFor(el), Math.min(1, g.w));
    g.w = w;
    g.x = Math.max(0, Math.min(g.x, 1 - w));
    g.y = Math.max(0, g.y);
    g.h = Math.max(floorFor(el), g.h);
    return g;
  }

  /* ---- grid-mode geometry (legacy sessions only) -------------------- */
  /* The whole block between the GRID markers is stripped from the free bundle.
     Leaving it in as unreachable code is how the grid behaviour came back the
     first time: the rounding was "harmless dead code" until a path reached it,
     and a reader could not tell which maths a given build was using. */
  /*__GRID_BEGIN__*/
  function tracks(el, prop) {
    var raw = getComputedStyle(el.parentElement)[prop] || '';
    var out = [];
    raw.split(' ').forEach(function (v) {
      var n = parseFloat(v);
      if (!isNaN(n)) out.push(n);
    });
    return out;
  }
  function gapOf(el) {
    var g = parseFloat(getComputedStyle(el.parentElement).rowGap);
    return isNaN(g) ? GAP_FALLBACK : g;
  }
  function offsets(sizes, gap) {
    var out = [], acc = 0;
    for (var i = 0; i < sizes.length; i++) { out.push(acc); acc += sizes[i] + gap; }
    return out;
  }
  function colCount(el) {
    var n = tracks(el, 'gridTemplateColumns').length;
    return n || COLS;
  }
  function gridGeomOf(el) {
    var cs = getComputedStyle(el);
    var xs = parseInt(cs.gridColumnStart, 10), xe = parseInt(cs.gridColumnEnd, 10);
    var ys = parseInt(cs.gridRowStart, 10), ye = parseInt(cs.gridRowEnd, 10);
    if (isNaN(xs) || isNaN(ys)) return {x: 0, y: 0, w: 1, h: 1};
    return {x: xs - 1, y: ys - 1,
            w: Math.max(1, (isNaN(xe) ? xs + 1 : xe) - xs),
            h: Math.max(1, (isNaN(ye) ? ys + 1 : ye) - ys)};
  }
  function applyGridGeom(el, g) {
    el.style.gridColumn = (g.x + 1) + ' / span ' + Math.max(1, g.w);
    el.style.gridRow = (g.y + 1) + ' / span ' + Math.max(1, g.h);
  }
  function nearest(offs, px) {
    var best = 0, bestD = Infinity;
    for (var i = 0; i < offs.length; i++) {
      var d = Math.abs(offs[i] - px);
      if (d < bestD) { bestD = d; best = i; }
    }
    return best;
  }
  function snapCol(el, px) {
    return nearest(offsets(tracks(el, 'gridTemplateColumns'), gapOf(el)), px);
  }
  function snapRow(el, py) {
    return nearest(offsets(tracks(el, 'gridTemplateRows'), gapOf(el)), py);
  }
  /*__GRID_END__*/

  /* Mode dispatch, so the gesture code below can be written once. Written
     rather than stripped, because readGeom/writeGeom are called on every
     gesture and must resolve to something in both builds. */
  function readGeom(el) {
    if (FREE) return geomOf(el);
    /*__GRID_BEGIN__*/ return gridGeomOf(el); /*__GRID_END__*/
  }
  function writeGeom(el, g) {
    if (FREE) { applyGeom(el, g); return; }
    /*__GRID_BEGIN__*/ applyGridGeom(el, g); /*__GRID_END__*/
  }

  function ghost(el) {
    var grid = el.parentElement;
    var gh = grid.querySelector('.ly-ghost');
    if (!gh) {
      gh = document.createElement('div');
      gh.className = 'ly-ghost';
      grid.appendChild(gh);
    }
    return gh;
  }
  /* Does the given card currently overlap ANY other tile by a meaningful
   * area? Used only during a gesture to paint the affordance red -- dropping
   * with an overlap is allowed (the user asked for a warning, not a block,
   * and forbidding the drop could strand a card under another one). */
  function overlapHit(el) {
    var r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    var rects = (drag && drag.otherRects) || null;
    if (!rects) {
      rects = [];
      var tiles = document.querySelectorAll('.tile');
      for (var i = 0; i < tiles.length; i++) {
        var t = tiles[i];
        if (t === el) continue;
        var tb = t.getBoundingClientRect();
        if (tb.width > 0 && tb.height > 0) rects.push(tb);
      }
    }
    for (var j = 0; j < rects.length; j++) {
      var b = rects[j];
      var ix = Math.min(r.right, b.right) - Math.max(r.left, b.left);
      var iy = Math.min(r.bottom, b.bottom) - Math.max(r.top, b.top);
      if (ix <= 0 || iy <= 0) continue;
      var inter = ix * iy;
      var smaller = Math.min(r.width * r.height, b.width * b.height);
      /* Require ~5% of the smaller card to be covered: a 1px seam while
       * nudging cards past each other should not trip the alarm. */
      if (smaller > 0 && inter / smaller > 0.05) return true;
    }
    return false;
  }

  function paintGhost(el, g, hit) {
    var gh = ghost(el);
    if (hit) gh.classList.add('ly-overlap'); else gh.classList.remove('ly-overlap');
    /*__GRID_BEGIN__*/
    if (!FREE) {
      var grid = el.parentElement;
      var cols = tracks(el, 'gridTemplateColumns');
      var rows = tracks(el, 'gridTemplateRows');
      var cg = gapOf(el);
      var x = offsets(cols, cg)[g.x] || 0;
      var y = offsets(rows, cg)[g.y] || 0;
      var w = 0, j;
      for (j = g.x; j < g.x + g.w && j < cols.length; j++) w += cols[j];
      w += cg * Math.max(0, g.w - 1);
      var h = 0;
      for (j = g.y; j < g.y + g.h && j < rows.length; j++) h += rows[j];
      h += cg * Math.max(0, g.h - 1);
      var gr = grid.getBoundingClientRect(), er = el.getBoundingClientRect();
      gh.style.left = (er.left - gr.left + x) + 'px';
      gh.style.top = (er.top - gr.top + y) + 'px';
      gh.style.width = w + 'px';
      gh.style.height = h + 'px';
      gh.classList.add('on');
      return;
    }
    /*__GRID_END__*/
    /* Free mode: the ghost is the card's proposed rectangle, in the same units
     * the card itself uses. Percentages rather than pixels for the horizontal,
     * so the outline stays glued to the card while the window is being resized
     * mid-drag. */
    var host = canvasOf(el);
    gh.style.left = (g.x * 100) + '%';
    gh.style.top = g.y + 'px';
    gh.style.width = (g.w * 100) + '%';
    gh.style.height = g.h + 'px';
    /* The canvas has a fixed height from the server. A card dragged past it
     * would land outside the scrollable area, so the canvas is grown live for
     * the duration of the gesture and restored on release. */
    if (host && g.y + g.h > host.offsetHeight) {
      host.style.height = (g.y + g.h) + 'px';
    }
    gh.classList.add('on');
  }
  function clearGhost() {
    Array.prototype.forEach.call(document.querySelectorAll('.ly-ghost.on'), function (n) {
      n.classList.remove('on');
      n.classList.remove('ly-overlap');
    });
  }

  function isMapCard(el) {
    if (!el || !el.classList || !el.classList.contains('chart-card')) return false;
    if (el.classList.contains('ly-map-card') || el.getAttribute('data-chart-type') === 'map_plot') return true;
    return !!(el.querySelector && el.querySelector('.ly-gl-canvas-wrap, .maplibregl-map, .maplibregl-canvas, .lytrize-map-3d'));
  }

  function isMapSurfaceTarget(t, el) {
    if (!t || !t.closest) return false;
    if (t.closest('.ly-gl-canvas-wrap, .maplibregl-map, .maplibregl-canvas, .lytrize-map-3d, .ly-map-hud')) return true;
    return isMapCard(el) && !!t.closest('.chart');
  }

  function select(el, opts) {
    Array.prototype.forEach.call(
      document.querySelectorAll('.ly-selected, .ly-focus-card, .ly-focus-tile'),
      function (n) {
        n.classList.remove('ly-selected');
        n.classList.remove('ly-focus-card');
        n.classList.remove('ly-focus-tile');
      });
    if (el) {
      el.classList.add('ly-selected');
      /* Lift the CARD as well as the outline, and lift its TILE when the card
       * is nested one -- a chart-card's plot can extend past its own box and
       * stay under a neighbour otherwise. DOM order alone decides who wins
       * between two absolutely-positioned tiles, so a card placed earlier in
       * the board could never be brought forward by clicking it. */
      var tile = (el.closest && el.closest('.tile')) || el;
      if (tile && tile !== el && tile.classList) tile.classList.add('ly-focus-tile');
      el.classList.add('ly-focus-card');
      var skipFocus = opts && opts.skipFocus;
      var active = document.activeElement;
      if (!skipFocus && el.focus && !(active && el.contains(active) &&
          active.matches && active.matches('input, select, textarea, [contenteditable], .maplibregl-canvas, .lytrize-map-3d'))) {
        try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); }
      }
    }
  }
  /* Refit ECharts after a dashboard card changes size. Single-flight per
   * card via requestAnimationFrame: called on EVERY pointermove of a resize
   * drag, an unthrottled chart.resize() here doubled the paint cost on top of
   * the view's own ResizeObserver and visibly stuttered the drag. */
  function refit(el) {
    var root = el.querySelector('.chart');
    if (!root || !window.echarts) return;
    if (el.__lyRefitPending) return;
    el.__lyRefitPending = true;
    requestAnimationFrame(function () {
      el.__lyRefitPending = false;
      try {
        var chart = window.echarts.getInstanceByDom(root);
        if (chart) chart.resize();
      } catch (e) {}
    });
  }
  /* ---- gestures ------------------------------------------------------- */
  var drag = null;
  function begin(mode, edge) {
    return function (ev) {
      /* Every draggable family has to be listed here AND in cards(): the
         pointerdown handler in decorate() fires the gesture, but this
         resolves it to the card actually being dragged. A family present in
         one list and not the other looks fine -- buttons appear, hover
         works -- and then silently does nothing on drag, because
         closest() returns null and we return early. */
      var card = ev.currentTarget.closest(
        '.chart-card, .kpi-card, .slicer-card, .title-card, .timestamp-card, .story-card');
      if (!card) return;
      ev.preventDefault();
      ev.stopPropagation();
      select(card);
      var r = card.getBoundingClientRect();
      var otherRects = [];
      Array.prototype.forEach.call(document.querySelectorAll('.tile'), function (t) {
        if (t === card) return;
        var tb = t.getBoundingClientRect();
        if (tb.width > 0 && tb.height > 0) otherRects.push(tb);
      });
      var host = canvasOf(card);
      var hostMinH = host ? host.offsetHeight : 0;
      try { ev.currentTarget.setPointerCapture(ev.pointerId); } catch (e) {}
      drag = {mode: mode, edge: edge, el: card, start: readGeom(card),
              grabX: ev.clientX, grabY: ev.clientY,
              originX: r.left, originY: r.top,
              canvasW: canvasSize(card).w,
              hostMinH: hostMinH,
              otherRects: otherRects, pending: null};
      document.body.classList.add('ly-dragging');
      card.classList.add('ly-working');
      card.classList.remove('ly-overlap');
    };
  }

  function move(ev) {
    if (!drag) return;
    var el = drag.el;
    var g = {x: drag.start.x, y: drag.start.y,
             w: drag.start.w, h: drag.start.h};
    var dx = ev.clientX - drag.grabX, dy = ev.clientY - drag.grabY;

    if (FREE) {
      /* Pixel-for-pixel, no pitch, no rounding. The grab offset was captured at
       * pointerdown, so the card keeps the exact point under the cursor rather
       * than jumping -- the same correction the grid version needed, but here it
       * is the difference between the card following the mouse and lagging
       * behind it by half its own size. */
      var c = {w: drag.canvasW || canvasSize(el).w};
      if (drag.mode === 'move') {
        g.x = drag.start.x + dx / c.w;
        g.y = drag.start.y + dy;
      } else {
        /* Resize only the hit edges. A left/top resize fixes the opposite
         * edge; side resizes never change the perpendicular dimension. */
        var edge = drag.edge || '';
        var left = edge.indexOf('left') >= 0;
        var right = edge.indexOf('right') >= 0;
        var top = edge.indexOf('top') >= 0;
        var bottom = edge.indexOf('bottom') >= 0;
        if (left) { g.x = drag.start.x + dx / c.w; g.w = drag.start.w - dx / c.w; }
        else if (right) { g.w = drag.start.w + dx / c.w; }
        if (top) { g.y = drag.start.y + dy; g.h = drag.start.h - dy; }
        else if (bottom) { g.h = drag.start.h + dy; }
      }
      clampGeom(g, el);
      if (drag.mode === 'resize') {
        var minH = floorFor(el);
        var minW = minWidthFor(el);
        if (edge.indexOf('left') >= 0) {
          var fixedRight = drag.start.x + drag.start.w;
          g.w = Math.max(minW, Math.min(fixedRight, g.w));
          g.x = fixedRight - g.w;
        } else if (edge.indexOf('right') >= 0) {
          g.x = drag.start.x;
          g.w = Math.max(minW, Math.min(1 - g.x, g.w));
        }
        if (edge.indexOf('top') >= 0) {
          var fixedBottom = drag.start.y + drag.start.h;
          g.h = Math.max(minH, Math.min(fixedBottom, g.h));
          g.y = fixedBottom - g.h;
        } else if (edge.indexOf('bottom') >= 0) {
          g.y = drag.start.y;
          g.h = Math.max(minH, g.h);
        }
      }
    }
    /*__GRID_BEGIN__*/
    else {
      var gr = el.parentElement.getBoundingClientRect();
      if (drag.mode === 'move') {
        g.x = snapCol(el, ev.clientX - drag.grabX - gr.left
                         + (drag.originX - gr.left));
        g.y = snapRow(el, ev.clientY - drag.grabY - gr.top
                         + (drag.originY - gr.top));
      } else {
        var cols = tracks(el, 'gridTemplateColumns');
        var rows = tracks(el, 'gridTemplateRows');
        var pitchX = (cols[0] || 1) + gapOf(el);
        var pitchY = (rows[0] || 1) + gapOf(el);
        if (drag.edge !== 'bottom') g.w = drag.start.w + Math.round(dx / pitchX);
        if (drag.edge !== 'right')  g.h = drag.start.h + Math.round(dy / pitchY);
      }
      var n = colCount(el);
      g.x = Math.max(0, Math.min(g.x, n - 1));
      g.w = Math.max(1, Math.min(g.w, n - g.x));
      g.h = Math.max(1, g.h);
      g.y = Math.max(0, g.y);
    }
    /*__GRID_END__*/
    drag.pending = g;
    /* The CARD follows the pointer, not just the ghost outline. A dashed
     * rectangle that moves while the card stays put reads as "this will happen
     * if you let go", which is a weaker and slower way to arrange a board than
     * the window-manager behaviour people already have in their hands. */
    if (FREE && drag.mode === 'move') {
      el.style.left = (g.x * 100) + '%';
      el.style.top = g.y + 'px';
    } else {
      writeGeom(el, g);
      refit(el);
    }
    var hit = false;
    if (FREE) {
      hit = overlapHit(el);
      if (hit) el.classList.add('ly-overlap'); else el.classList.remove('ly-overlap');
    } else {
      el.classList.remove('ly-overlap');
    }
    paintGhost(el, g, hit);
  }

  function end() {
    if (!drag) return;
    document.body.classList.remove('ly-dragging');
    if (drag.el) {
      drag.el.classList.remove('ly-working');
      drag.el.classList.remove('ly-overlap');
    }
    var d = drag;
    drag = null;
    clearGhost();
    if (!d.pending) return;
    var g = d.pending, b = d.start;
    writeGeom(d.el, g);
    refit(d.el);
    var host = canvasOf(d.el);
    syncCanvasHeight(host);
    if (!bridge) return;
    var same = Math.abs(g.x - b.x) < 0.0005 && Math.abs(g.y - b.y) < 0.5 &&
               Math.abs(g.w - b.w) < 0.0005 && Math.abs(g.h - b.h) < 0.5;
    if (same) return;   // a click that never moved is not a layout change
    /* Final geometry only: Python re-renders exactly once per gesture. */
    bridge.geometryChanged(uidOf(d.el), JSON.stringify(g));
  }

  /* Arrow keys nudge the selected card; Shift crosses a whole row. A layout
   * tool with no keyboard path is not a finished one -- this is the same
   * affordance Executive Matrix both provide for aligned placement. */
  function keyNav(ev) {
    var el = document.activeElement;
    if (!el || !el.classList || !el.classList.contains('ly-selected')) return;
    var g = readGeom(el), hit = true;
    /* Nudge in PIXELS on the free canvas, not in cells. A one-cell step on a
     * free board is a jump of a third of the screen, which is the opposite of
     * fine alignment; Shift takes a bigger stride for coarse moves. */
    var stepPx = ev.shiftKey ? 40 : 10;
    var stepX = FREE ? (canvasSize(el).w > 0 ? stepPx / canvasSize(el).w : 0)
                     : (ev.shiftKey ? 2 : 1);
    var step = FREE ? stepPx : (ev.shiftKey ? 2 : 1);
    var resize = !!(ev.altKey || ev.ctrlKey || ev.metaKey);
    if (ev.key === 'ArrowLeft') { if (resize) g.w -= stepX; else g.x -= stepX; }
    else if (ev.key === 'ArrowRight') { if (resize) g.w += stepX; else g.x += stepX; }
    else if (ev.key === 'ArrowUp') { if (resize) g.h -= step; else g.y -= step; }
    else if (ev.key === 'ArrowDown') { if (resize) g.h += step; else g.y += step; }
    else hit = false;
    if (!hit) return;
    ev.preventDefault();
    if (FREE) {
      clampGeom(g, el);
    }
    /*__GRID_BEGIN__*/
    else {
      var n = colCount(el);
      g.x = Math.max(0, Math.min(g.x, n - 1));
      g.w = Math.max(1, Math.min(g.w, n - g.x));
      g.h = Math.max(1, g.h);
      g.y = Math.max(0, g.y);
    }
    /*__GRID_END__*/
    writeGeom(el, g);
    refit(el);
    syncCanvasHeight(canvasOf(el));
    /* Brief glow so the keyboard nudge registers visually. */
    el.classList.add('ly-working');
    clearTimeout(el.__lyFlashTimer);
    el.__lyFlashTimer = setTimeout(function () {
      el.classList.remove('ly-working');
    }, 700);
    if (bridge) bridge.geometryChanged(uidOf(el), JSON.stringify(g));
  }
  /* ---- chrome --------------------------------------------------------- */
  function btn(label, title, fn, kind) {
    var b = document.createElement('button');
    b.className = 'ly-btn' + (kind ? (' ly-btn-' + kind) : '');
    b.textContent = label;
    b.title = title;
    b.type = 'button';
    b.addEventListener('pointerdown', function (ev) {
      ev.stopPropagation();
    });
    b.addEventListener('click', function (ev) {
      ev.stopPropagation();
      fn();
    });
    return b;
  }

  function decorate(el) {
    if (el.querySelector('.ly-sel')) return;
    var uid = uidOf(el);

    var sel = document.createElement('div');
    sel.className = 'ly-sel';
    el.appendChild(sel);

    var grip = document.createElement('div');
    grip.className = 'ly-grip';
    grip.textContent = '\u2838';
    grip.title = 'Drag to move';
    grip.addEventListener('pointerdown', begin('move'));
    el.appendChild(grip);

    /* The action bar lives inside the page, so the per-card operations that
     * used to be Qt buttons are now bridge calls back into the page's own
     * dialogs. A KPI card gets its OWN operations: "notes" and "style" name
     * chart concepts that do not exist for a KPI, so offering them there meant
     * pressing one ran a chart handler against a KPI index. */
    var bar = document.createElement('div');
    bar.className = 'ly-bar';
    var act = function (a) {
      return function () { if (bridge) bridge.actionRequested(uid, a); };
    };
    if (el.classList.contains('kpi-card')) {
      bar.appendChild(btn('\u270E', 'Edit KPI', act('kpi-edit')));
      /* Free canvas: position IS the order, so up/down reordering is
       * meaningless here (it meant something on the old grid). Edit +
       * remove only. */
      bar.appendChild(btn('\u2715', 'Remove KPI', act('kpi-delete'), 'danger'));
    } else if (el.classList.contains('slicer-card')) {
      /* Its own operations, for the same reason the KPI has its own: "notes"
         and "style" name chart concepts that mean nothing for a slicer, and
         offering them ran a chart handler against a slicer index. */
      /* Slicer cards likewise get edit + remove + clear only: no up/down
       * on a free canvas (see the KPI note above). Clear empties the
       * selection without removing the card. */
      bar.appendChild(btn('\u270E', 'Edit slicer', act('slicer-edit')));
      bar.appendChild(btn('\u2715', 'Remove slicer', act('slicer-delete'), 'danger'));
      /* Clearing sits next to Remove, so the two must not be confusable: the
         glyph is an eraser (not another x) and the swatch is neutral slate
         rather than the accent, which is what Remove wears. */
      bar.appendChild(btn('\u21BA', 'Clear selection \u2014 keep the slicer', function () {
        var triggerEl = null;
        Array.prototype.forEach.call(el.querySelectorAll('input[type="text"], input.slicer-search'), function (inp) {
          inp.value = '';
          triggerEl = triggerEl || inp;
        });
        Array.prototype.forEach.call(el.querySelectorAll('input[type="range"], input[type="date"]'), function (inp) {
          var role = inp.getAttribute('data-ly-role');
          if (inp.type === 'date') {
            if (role === 'low-date' && inp.min !== '') inp.value = inp.min;
            else if (role === 'high-date' && inp.max !== '') inp.value = inp.max;
            else inp.value = '';
          }
          else if (role === 'low' && inp.min !== '') inp.value = inp.min;
          else if (role === 'high' && inp.max !== '') inp.value = inp.max;
          triggerEl = triggerEl || inp;
        });
        Array.prototype.forEach.call(el.querySelectorAll('select'), function (sel) {
          if (sel.getAttribute('data-ly-role') === 'mode') return;
          sel.selectedIndex = 0;
          if (sel.multiple) {
            Array.prototype.forEach.call(sel.options, function (opt) { opt.selected = false; });
          }
          triggerEl = triggerEl || sel;
        });
        Array.prototype.forEach.call(el.querySelectorAll('input[type="checkbox"]'), function (cb) {
          if (cb.checked) {
            cb.checked = false;
            triggerEl = triggerEl || cb;
          }
        });
        if (window.__lytrizeDrawAll) window.__lytrizeDrawAll();
        if (triggerEl && triggerEl.tagName === 'INPUT' && (triggerEl.type === 'text' || triggerEl.type === 'search')) {
          triggerEl.dispatchEvent(new Event('input', {bubbles: true}));
        }
        if (triggerEl) triggerEl.dispatchEvent(new Event('change', {bubbles: true}));
        if (bridge) bridge.actionRequested(uid, 'slicer-clear');
      }, 'clear'));
    } else if (el.classList.contains('story-card')) {
      bar.appendChild(btn('\u270E', 'Edit card', act('story-edit')));
      bar.appendChild(btn('\u2715', 'Remove card', act('story-delete'), 'danger'));
    } else if (el.classList.contains('title-card') || el.classList.contains('timestamp-card')) {
      /* No bar at all for heading / timestamp cards. */
    } else {
      /* The pencil OPENS this chart in the Analysis page (bound settings
         form) -- it never edited notes inline, so the old "Edit analysis
         notes" tooltip was a lie that sent users hunting for a dialog that
         did not exist. Notes are edited by clicking the notes text itself
         (contenteditable, blur-committed). Style/move live in the Analysis
         page too, so the middle three buttons were removed: they duplicated
         that surface and their handlers raced the drag the user was still
         performing. Delete stays: it is the one destructive action that
         belongs on the board. */
      bar.appendChild(btn('\u270E', 'Edit chart in Analysis', act('open-analysis')));
      bar.appendChild(btn('\u229E', 'Add slicer for this chart', act('slicer-add')));
      /* Note styling is per-card, so it needs a home on the card. Editing the
         text was already possible by clicking it; what had no surface at all
         was styling THIS note -- background colour, transparency, ink. */
      bar.appendChild(btn('\u25A4', "Style this chart's note", act('note-style')));
      bar.appendChild(btn('\u2715', 'Remove chart', act('delete'), 'danger'));
    }
    el.appendChild(bar);

    if (isMapCard(el)) el.classList.add('ly-map-card');
    el.tabIndex = 0;
    el.addEventListener('pointerdown', function (ev) {
      if (isMapSurfaceTarget(ev.target, el)) {
        select(el, { skipFocus: true });
        return;
      }
      select(el);
    });

    /* Free canvas only: the card body itself is a drag handle, the way a window
     * manager behaves. Grid mode is left alone -- there the plot fills the card
     * and stealing every pointerdown would break Plotly's own pan/zoom.
     *
     * Guarded against interactive descendants, and deliberately NOT the plot:
     * the plot is skipped too, because dragging a chart is a real gesture in
     * its own right and taking it away would be a regression. The grip, the
     * grip and the action bar keep their own handlers. */
    if (FREE) {
      var se = document.createElement('div');
      se.className = 'ly-resize-se';
      se.title = 'Drag to resize';
      se.innerHTML = '<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true">' +
        '<path d="M9 1L1 9M9 5L5 9" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
      se.addEventListener('pointerdown', begin('resize', 'bottomright'));
      el.appendChild(se);

      el.addEventListener('pointermove', function (ev) {
        if (drag || pendingPointer) return;
        var t = ev.target;
        if (t && t.closest && t.closest('.ly-grip, .ly-bar, .ly-resize-se, button, input, select, textarea, label, [contenteditable]')) {
          el.style.cursor = '';
          return;
        }
        var mapCard = isMapCard(el);
        var rect = el.getBoundingClientRect(), pad = mapCard ? 5 : 9;
        var west = ev.clientX - rect.left <= pad;
        var east = rect.right - ev.clientX <= pad;
        var north = ev.clientY - rect.top <= pad;
        var south = rect.bottom - ev.clientY <= pad;
        var edge = (north ? 'top' : (south ? 'bottom' : '')) +
                   (west ? 'left' : (east ? 'right' : ''));
        if (edge === 'topleft' || edge === 'bottomright') el.style.cursor = 'nwse-resize';
        else if (edge === 'topright' || edge === 'bottomleft') el.style.cursor = 'nesw-resize';
        else if (edge === 'left' || edge === 'right') el.style.cursor = 'ew-resize';
        else if (edge === 'top' || edge === 'bottom') el.style.cursor = 'ns-resize';
        else if (mapCard && !isMapSurfaceTarget(t, el)) el.style.cursor = 'grab';
        else el.style.cursor = '';
      });
      el.addEventListener('pointerleave', function () {
        if (!drag) el.style.cursor = '';
      });

      el.addEventListener('pointerdown', function (ev) {
        if (ev.button !== 0) return;
        var t = ev.target;
        if (t.closest && t.closest('.ly-grip, .ly-bar, .ly-sel, .ly-resize-se, ' +
                                    'button, input, select, textarea, label, ' +
                                    '[contenteditable], ' +
                                    '.notes, .slicer-body')) return;
        var mapCard = isMapCard(el);
        var rect = el.getBoundingClientRect(), pad = mapCard ? 5 : 9;
        var west = ev.clientX - rect.left <= pad;
        var east = rect.right - ev.clientX <= pad;
        var north = ev.clientY - rect.top <= pad;
        var south = rect.bottom - ev.clientY <= pad;
        var edge = (north ? 'top' : (south ? 'bottom' : '')) +
                   (west ? 'left' : (east ? 'right' : ''));
        if (!edge && isMapSurfaceTarget(t, el)) return;
        /* A click remains a chart click. Start the edit gesture only after a
         * small movement threshold; this also avoids stealing simple plot
         * hover/click interactions while allowing a drag from anywhere. */
        pendingPointer = {el: el, x: ev.clientX, y: ev.clientY,
                          pointerId: ev.pointerId, edge: edge || null,
                          eventTarget: ev.target};
      });
    }
  }

  /* KPI edits are content-only changes. Update their live DOM cards in place
   * instead of serializing the whole dataset and reloading every ECharts view. */
  function syncKpis(kpis, geometry) {
    var host = document.getElementById('board');
    if (!host) return;
    kpis = Array.isArray(kpis) ? kpis : [];
    geometry = geometry || {};
    var keep = Object.create(null);
    kpis.forEach(function (kpi, index) {
      var key = String(index), card = host.querySelector(
        '.kpi-card[data-kpi="' + key + '"]'), geom = geometry[key] || {};
      keep[key] = true;
      if (!card) {
        card = document.createElement('section');
        card.className = 'tile kpi-card';
        card.setAttribute('data-kpi', key);
        var content = document.createElement('div');
        content.className = 'kpi';
        content.setAttribute('data-ly-kpi', key);
        var label = document.createElement('div');
        label.className = 'kpi-label';
        var value = document.createElement('strong');
        value.className = 'kpi-value';
        var delta = document.createElement('div');
        delta.className = 'kpi-delta';
        delta.setAttribute('data-ly-kpi-delta', key);
        var spark = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        spark.setAttribute('viewBox', '0 0 120 32');
        /* The path is drawn in a fixed 120-unit space, so without this the
         * card's own width either stretched the stroke or letterboxed the
         * plot into the middle of the card -- the fixed gap on both sides.
         * 'none' lets the trend fill the width it is actually given. */
        spark.setAttribute('preserveAspectRatio', 'none');
        spark.setAttribute('role', 'img'); spark.setAttribute('aria-label', 'KPI trend');
        spark.classList.add('kpi-sparkline');
        content.appendChild(label); content.appendChild(value);
        content.appendChild(spark); content.appendChild(delta); card.appendChild(content);
        host.appendChild(card);
        decorate(card);
      }
      card.style.left = (Number(geom.x || 0) * 100) + '%';
      card.style.top = Number(geom.y || 0) + 'px';
      card.style.width = (Number(geom.w || 0.3) * 100) + '%';
      /* Fall back to the KPI floor, not the 120px CHART floor: a card that has
       * never been placed should not start life half empty. */
      card.style.height = Math.max(KPI_MIN_H, Number(geom.h || KPI_DEFAULT_H)) + 'px';

      var kpiBox = card.querySelector('.kpi');
      var labelNode = card.querySelector('.kpi-label');
      var valueNode = card.querySelector('.kpi-value');
      var deltaNode = card.querySelector('.kpi-delta');
      var sparkNode = card.querySelector('.kpi-sparkline');
      /* Per-card appearance overrides ride on kpi.style; each overridden
       * property sets its matching data-ly-nostyle-* attribute so global
       * style refreshes leave this card's overrides completely intact. */
      var kpiStyle = kpi.style || {};
      var kpiValueColor = kpiStyle.value_color || '';
      var kpiLabelColor = kpiStyle.label_color || '';
      var kpiCardBg = kpiStyle.card_bg || '';
      var kpiBorderColor = kpiStyle.border_color || '';
      var kpiRadius = kpiStyle.border_radius;
      var kpiValSize = kpiStyle.val_size;
      var kpiLabelSize = kpiStyle.label_size;
      var kpiLabelUpper = kpiStyle.label_upper;
      var kpiValAlign = String(kpiStyle.val_align || '').toLowerCase();
      var kpiLabelAlign = String(kpiStyle.label_align || '').toLowerCase();
      var kpiGap = kpiStyle.gap;
      var kpiPad = kpiStyle.pad;
      var kpiFont = String(kpiStyle.font_family || '');

      if (kpiCardBg) { card.style.background = kpiCardBg; card.setAttribute('data-ly-nostyle', '1'); card.setAttribute('data-ly-nostyle-bg', '1'); }
      else { card.style.background = ''; card.removeAttribute('data-ly-nostyle'); card.removeAttribute('data-ly-nostyle-bg'); }
      if (kpiBorderColor) { card.style.borderColor = kpiBorderColor; card.setAttribute('data-ly-nostyle-bd', '1'); }
      else { card.style.borderColor = ''; card.removeAttribute('data-ly-nostyle-bd'); }
      if (kpiRadius !== undefined && kpiRadius !== null && kpiRadius !== '') { card.style.borderRadius = Math.max(0, parseInt(kpiRadius, 10) || 0) + 'px'; card.setAttribute('data-ly-nostyle-radius', '1'); }
      else { card.style.borderRadius = ''; card.removeAttribute('data-ly-nostyle-radius'); }

      if (kpiBox) {
        if (kpiPad !== undefined && kpiPad !== null && kpiPad !== '') { kpiBox.style.padding = Math.max(0, parseInt(kpiPad, 10) || 0) + 'px'; kpiBox.setAttribute('data-ly-nostyle-pad', '1'); }
        else { kpiBox.style.padding = ''; kpiBox.removeAttribute('data-ly-nostyle-pad'); }
        if (kpiGap !== undefined && kpiGap !== null && kpiGap !== '') { kpiBox.style.rowGap = Math.max(0, parseInt(kpiGap, 10) || 0) + 'px'; kpiBox.setAttribute('data-ly-nostyle-gap', '1'); }
        else { kpiBox.style.rowGap = ''; kpiBox.removeAttribute('data-ly-nostyle-gap'); }
      }

      if (labelNode) {
        if (kpiFont) { labelNode.style.fontFamily = quoteFamily(kpiFont); labelNode.setAttribute('data-ly-nostyle-font', '1'); }
        else { labelNode.style.fontFamily = ''; labelNode.removeAttribute('data-ly-nostyle-font'); }
        if (kpiLabelColor) { labelNode.style.color = kpiLabelColor; labelNode.setAttribute('data-ly-nostyle-color', '1'); }
        else { labelNode.style.color = ''; labelNode.removeAttribute('data-ly-nostyle-color'); }
        if (kpiLabelSize !== undefined && kpiLabelSize !== null && kpiLabelSize !== '') { labelNode.style.fontSize = Math.max(7, parseInt(kpiLabelSize, 10) || 13) + 'px'; labelNode.setAttribute('data-ly-nostyle-size', '1'); }
        else { labelNode.style.fontSize = ''; labelNode.removeAttribute('data-ly-nostyle-size'); }
        if (kpiLabelUpper !== undefined && kpiLabelUpper !== null && kpiLabelUpper !== '') {
          var isUp = (kpiLabelUpper === true || kpiLabelUpper === 'uppercase' || kpiLabelUpper === 'true');
          labelNode.style.textTransform = isUp ? 'uppercase' : 'none';
          labelNode.setAttribute('data-ly-nostyle-upper', '1');
        } else { labelNode.style.textTransform = ''; labelNode.removeAttribute('data-ly-nostyle-upper'); }
        if (['left', 'center', 'right'].indexOf(kpiLabelAlign) >= 0) { labelNode.style.textAlign = kpiLabelAlign; labelNode.setAttribute('data-ly-nostyle-align', '1'); }
        else { labelNode.style.textAlign = ''; labelNode.removeAttribute('data-ly-nostyle-align'); }
      }

      /* Quote the family: "Times New Roman" is two words, and an unquoted
       * stack silently falls through to the default. */
      function quoteFamily(name) {
        return '"' + String(name).replace(/"/g, '') + '"';
      }
      if (valueNode) {
        if (kpiFont) { valueNode.style.fontFamily = quoteFamily(kpiFont); valueNode.setAttribute('data-ly-nostyle-font', '1'); }
        else { valueNode.style.fontFamily = ''; valueNode.removeAttribute('data-ly-nostyle-font'); }
        if (kpiValueColor) { valueNode.style.color = kpiValueColor; valueNode.setAttribute('data-ly-nostyle-color', '1'); }
        else { valueNode.style.color = ''; valueNode.removeAttribute('data-ly-nostyle-color'); }
        if (kpiValSize !== undefined && kpiValSize !== null && kpiValSize !== '') { valueNode.style.fontSize = Math.max(10, parseInt(kpiValSize, 10) || 32) + 'px'; valueNode.setAttribute('data-ly-nostyle-size', '1'); }
        else { valueNode.style.fontSize = ''; valueNode.removeAttribute('data-ly-nostyle-size'); }
        if (['left', 'center', 'right'].indexOf(kpiValAlign) >= 0) { valueNode.style.textAlign = kpiValAlign; valueNode.setAttribute('data-ly-nostyle-align', '1'); }
        else { valueNode.style.textAlign = ''; valueNode.removeAttribute('data-ly-nostyle-align'); }
      }

      if (deltaNode) {
        if (['left', 'center', 'right'].indexOf(kpiValAlign) >= 0) { deltaNode.style.textAlign = kpiValAlign; deltaNode.setAttribute('data-ly-nostyle-align', '1'); }
        else { deltaNode.style.textAlign = ''; deltaNode.removeAttribute('data-ly-nostyle-align'); }
      }
      if (sparkNode) {
        if (['left', 'center', 'right'].indexOf(kpiValAlign) >= 0) {
          sparkNode.style.marginLeft = kpiValAlign === 'left' ? '0' : 'auto';
          sparkNode.style.marginRight = kpiValAlign === 'right' ? '0' : 'auto';
          sparkNode.setAttribute('data-ly-nostyle-align', '1');
        } else {
          sparkNode.style.marginLeft = ''; sparkNode.style.marginRight = '';
          sparkNode.removeAttribute('data-ly-nostyle-align');
        }
      }

      var fullVal = String(kpi.prefix || '') + String(kpi.value == null ? '--' : kpi.value) + String(kpi.suffix || '');
      /* The unit lives on the card's own style, like every other per-card
       * override. Formatting happens HERE rather than in the model so the
       * canvas and the export cannot disagree. The exact value stays in the
       * tooltip: a shortened number is approximate by definition. */
      var kpiUnit = kpiStyle.unit;
      var shortVal = lyKpiShorten(kpi.value == null ? '--' : kpi.value, kpiUnit);
      var shownVal = shortVal
        ? String(kpi.prefix || '') + shortVal + String(kpi.suffix || '')
        : fullVal;
      if (labelNode) labelNode.textContent = String(kpi.label || kpi.name || 'KPI');
      if (valueNode) {
        valueNode.textContent = shownVal;
        if (shownVal !== fullVal) valueNode.title = fullVal;
        else valueNode.removeAttribute('title');
      }
      var sparkCfg = (kpi.sparkline && typeof kpi.sparkline === 'object') ? kpi.sparkline : null;
      var kpiPol = String(kpi.trend_polarity || '').toLowerCase();
      var kpiDir = String(kpi.trend_direction || '').toLowerCase();
      var kpiIsFlat = (kpiPol === 'neutral' || kpiDir === 'flat');
      var kpiIsBad = (kpiPol === 'bad' || kpiDir === 'down');
      if (deltaNode) {
        var hideDelta = sparkCfg && sparkCfg.show_delta === false;
        var deltaTxt = hideDelta ? '' : (kpi.delta != null ? String(kpi.delta) : (kpi.trend_change_pct == null ? '' : ((kpi.trend_change_pct >= 0 ? '\u25b2 ' : '\u25bc ') + Math.abs(Number(kpi.trend_change_pct)).toFixed(1) + '%')));
        deltaNode.textContent = deltaTxt;
        deltaNode.style.color = !deltaTxt ? '' : (kpiIsFlat ? '#94a3b8' : (kpiIsBad ? '#f87171' : '#34d399'));
        if (deltaTxt) deltaNode.title = kpiIsFlat ? 'Flat trend' : (kpiIsBad ? 'Negative trend' : 'Positive trend');
      }
      if (sparkNode) {
        if (sparkCfg) sparkNode.setAttribute('data-ly-sparkline', JSON.stringify(sparkCfg));
        else sparkNode.removeAttribute('data-ly-sparkline');
        if (window.__lytrizePaintKpiTrend) {
          window.__lytrizePaintKpiTrend(card, kpi.trend, kpi.trend_change_pct, kpi.trend_direction, sparkCfg, fullVal);
        } else {
          while (sparkNode.firstChild) sparkNode.removeChild(sparkNode.firstChild);
          var trend = Array.isArray(kpi.trend) ? kpi.trend : [];
          if (trend.length > 1 && !(sparkCfg && sparkCfg.enabled === false)) {
            var vals = trend.map(function (p) { return Number(p[1]); });
            var low = Math.min.apply(null, vals), high = Math.max.apply(null, vals), span = high - low || 1;
            var points = vals.map(function (v, i) { return (4 + i * 112 / (vals.length - 1)) + ',' + (27 - (v - low) * 21 / span); }).join(' ');
            var line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
            var sCol = (sparkCfg && sparkCfg.color_mode === 'custom' && sparkCfg.line_color) ? sparkCfg.line_color : (kpiIsFlat ? '#94a3b8' : (kpiIsBad ? '#ef4444' : '#22c55e'));
            line.setAttribute('points', points); line.setAttribute('fill', 'none');
            line.setAttribute('stroke', sCol);
            line.setAttribute('stroke-width', '2.3'); line.setAttribute('stroke-linecap', 'round');
            sparkNode.appendChild(line); sparkNode.style.display = 'block';
          } else sparkNode.style.display = 'none';
        }
      }

      /* GROW TO FIT -- and it MUST run LAST in this card's styling. The height
       * floor fits the DEFAULT type sizes, but every per-card override above
       * (val_size, label_size, a sparkline switched on) changes how much room
       * the content actually needs. Measuring before those are applied read the
       * default 32px, so a 44px number overflowed while the card still sat at
       * its floor -- clipped, because .kpi is overflow:hidden. Same idea as
       * fitSlicerCard: measure the real content, then take the larger of it and
       * the requested geometry. Never shrinks: the user's own resize wins. */
      (function fitKpiCard() {
        try {
          var box = card.querySelector('.kpi');
          if (!box) return;
          var need = 0, visible = 0;
          Array.prototype.forEach.call(box.children, function (child) {
            var r = child.getBoundingClientRect();
            if (r.height > 0 && getComputedStyle(child).position !== 'absolute') {
              need += r.height;
              visible += 1;
            }
          });
          if (!visible) return;
          var cs = getComputedStyle(box);
          need += parseFloat(cs.paddingTop || 0) + parseFloat(cs.paddingBottom || 0);
          need += parseFloat(cs.rowGap || 0) * Math.max(0, visible - 1);
          need += 4;   /* the card's own border plus a hairline of breathing room */
          var cardH = card.getBoundingClientRect().height;
          if (need > cardH + 0.5) {
            card.style.height = Math.ceil(need) + 'px';
            card.setAttribute('data-ly-selfsize', '1');
            return;
          }
        } catch (e) {}
      })();
    });
    Array.prototype.forEach.call(host.querySelectorAll('.kpi-card[data-kpi]'),
      function (card) {
        if (!keep[String(card.getAttribute('data-kpi'))]) card.remove();
      });
    syncCanvasHeight(host);
  }
  /* Reveal a card the user has just created: scroll it into view, select it
   * (which paints the outline AND gives it somewhere to be dragged from), and
   * mark it as new so it is findable among a wall of identical cards. The mark
   * clears itself after a few seconds -- it is a "here it is", not a badge. */
  function revealNew(selector) {
    var el = (typeof selector === 'string') ? document.querySelector(selector) : selector;
    if (!el) return false;
    el.classList.add('ly-new');
    /* The card object: a .chart-card spans the whole tile grid cell but its
       PLOT is only as tall as the chart, so lifting the tile alone still left
       the visible plot underneath a neighbour. Lift the card too. */
    var isCard = el.classList && el.classList.contains('chart-card');
    var tile = isCard ? (el.closest('.tile') || el.parentElement) : el;
    if (tile && tile !== el && tile.classList) tile.classList.add('ly-new');
    if (isCard) el.classList.add('ly-new-inner');
    try { el.scrollIntoView({block: 'nearest', inline: 'nearest', behavior: 'smooth'}); } catch (e) {}
    select(el);
    clearTimeout(el.__lyNewTimer);
    el.__lyNewTimer = setTimeout(function () {
      el.classList.remove('ly-new');
      el.classList.remove('ly-new-inner');
      if (tile && tile !== el && tile.classList) tile.classList.remove('ly-new');
    }, 4200);
    return true;
  }
  window.__lytrizeRevealNew = revealNew;
  /* Shorten a headline number (K/M/B/T). The twin of modules/kpi_units.py:
   * the canvas formats at RENDER time from the card's saved style, so the
   * canvas and the export print one identical string from one model. */
  function lyKpiShorten(raw, unit) {
    unit = String(unit || 'auto').toUpperCase();
    if (!unit || unit === 'AUTO') return '';
    var steps = [['T', 1e12], ['B', 1e9], ['M', 1e6], ['K', 1e3]];
    var names = steps.map(function (s) { return s[0]; });
    if (names.indexOf(unit) < 0) return '';
    var txt = String(raw == null ? '' : raw).replace(/[\s,\u00a0]/g, '');
    if (txt.slice(-1) === '%') txt = txt.slice(0, -1);
    var f = Number(txt);
    if (!isFinite(f) || txt === '') return '';
    function scaleOf(u) {
      for (var i = 0; i < steps.length; i++) if (steps[i][0] === u) return steps[i][1];
      return 1;
    }
    var sc = scaleOf(unit), mag = Math.abs(f) / sc;
    if (mag >= 1e4) {
      for (var i = 0; i < steps.length; i++) {
        if (steps[i][0] === unit) break;
        if (Math.abs(f) / steps[i][1] <= 9999) { unit = steps[i][0]; sc = steps[i][1]; mag = Math.abs(f) / sc; break; }
      }
    }
    if (mag < 1) {
      var found = null;
      for (var j = steps.length - 1; j >= 0; j--) {
        if (Math.abs(f) / steps[j][1] >= 1) { found = steps[j]; break; }
      }
      if (!found) return '';
      unit = found[0]; sc = found[1]; mag = Math.abs(f) / sc;
    }
    var v = f / sc;
    var out = (mag >= 1000) ? v.toFixed(0) : (mag >= 100) ? v.toFixed(1) : v.toFixed(2);
    return out.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + unit;
  }
  window.__lytrizeKpiShorten = lyKpiShorten;
  window.__lytrizeSyncKpis = syncKpis;
  /* Live slicer-card patch path (the counterpart of __lytrizeSyncKpis). This
   * was missing: every caller guarded on window.__lytrizeSyncSlicers, which
   * was undefined, so every slicer add/edit/remove silently no-op'd and the
   * board never showed the card until a full reload. */
  window.__lytrizeSyncSlicers = syncSlicers;

  /* Live standalone story/visual-card patch path: renders text/image cards in place. */
  function syncStories(items, geometry) {
    var host = document.getElementById('board');
    if (!host) return;
    items = Array.isArray(items) ? items : [];
    geometry = geometry || {};
    var keep = Object.create(null);
    items.forEach(function (item, idx) {
      if (!item || !item.uid) return;
      var uid = String(item.uid), html = String(item.html || '');
      keep[uid] = true;
      var g = geometry[uid] || {};
      var card = null;
      Array.prototype.some.call(host.querySelectorAll('.story-card[data-uid]'), function (c) {
        if (c.getAttribute('data-uid') === uid) { card = c; return true; }
        return false;
      });
      var isNew = !card;
      if (html) {
        var tmp = document.createElement('div');
        tmp.innerHTML = html;
        var fresh = tmp.firstElementChild;
        if (fresh) {
          if (g.x !== undefined) fresh.style.left = (Number(g.x) * 100) + '%';
          if (g.y !== undefined) fresh.style.top = Number(g.y) + 'px';
          if (g.w !== undefined) fresh.style.width = (Number(g.w) * 100) + '%';
          fresh.style.height = (g.h !== undefined ? Math.max(STORY_MIN_H, Number(g.h)) : 180) + 'px';
          if (isNew) {
            fresh.classList.add('ly-new');
            fresh.style.zIndex = String(120 + idx);
            host.appendChild(fresh);
            setTimeout(function () { if (fresh && fresh.classList) fresh.classList.remove('ly-new'); }, 4200);
          } else {
            fresh.style.zIndex = card.style.zIndex || String(120 + idx);
            card.parentNode.replaceChild(fresh, card);
          }
          decorate(fresh);
        }
      }
    });
    Array.prototype.forEach.call(host.querySelectorAll('.story-card[data-uid]'), function (c) {
      if (!keep[String(c.getAttribute('data-uid') || '')]) c.remove();
    });
    syncCanvasHeight(host);
  }
  window.__lytrizeSyncStories = syncStories;

  /* Slicer cards are also content-only board changes. Rebuilding the report
   * for add/edit/remove used to serialize the full data payload and reload all
   * charts. Create the controls in place; the live-filter worker receives the
   * new definitions and supplies list options without blocking this document.
   * Python keeps the full regeneration fallback for widget families that are
   * not represented by the live select controls yet. */
  function syncSlicers(slicers, geometry) {
    var host = document.getElementById('board');
    if (!host) return;
    slicers = Array.isArray(slicers) ? slicers : [];
    geometry = geometry || {};
    var keep = Object.create(null);

    /* A range control is TALLER and WIDER than any other slicer control: two
     * date boxes over a track. Every wrapper between it and the card has to
     * stack and be allowed to shrink, or the row-flex layout refuses to
     * narrow the box and the control spills out of its own tile. This runs
     * after insertion, when the ancestors actually exist. */
    /* Keep the WHOLE date readable. A native date field needs roughly 88px to
     * show mm/dd/yyyy plus its picker button; below that it silently clips the
     * year ("01/01/2"), which reads as a broken control. This has to run with
     * the card IN the document -- measured while detached, every width is 0. */
    function fitRangeDates(root) {
      var host = root || document;
      [].forEach.call(host.querySelectorAll('.ly-range-date'), function (el) {
        var w = el.getBoundingClientRect().width;
        if (w) el.classList.toggle('ly-range-date-tight', w < 88);
      });
    }
    if (!window.__lyFitRangeDatesResizeBound) {
      window.__lyFitRangeDatesResizeBound = true;
      window.addEventListener('resize', function () {
        fitRangeDates(document);
        Array.prototype.forEach.call(document.querySelectorAll('.ly-range[data-ly-paint]'), function (rb) {
          if (typeof rb.__lyPaintFill === 'function') rb.__lyPaintFill();
        });
      });
    }

    function stackRange(cardBody) {
      if (!cardBody || !cardBody.querySelector) return;
      var rng = cardBody.querySelector('.ly-range');
      if (!rng) return;
      fitRangeDates(cardBody);
      var n = rng.parentElement;
      while (n && n !== cardBody.parentElement) {
        if (n.classList) n.classList.add('ly-range-body');
        n = n.parentElement;
      }
      if (cardBody.classList) cardBody.classList.add('ly-range-body');
    }

    function controlFor(slicer, spec, selected, key) {
      var widget = String(slicer.widget || 'list').toLowerCase();
      var uidStr = String(slicer.uid || ('slicer-' + key));
      var body = document.createElement('div');
      body.className = 'slicer-controls';
      if (widget === 'list') {
        var list = document.createElement('div');
        var listOrient = (slicer.style && String(slicer.style.list_orientation || '').toLowerCase() === 'horizontal');
        list.className = listOrient ? 'slicer-list slicer-list-horizontal' : 'slicer-list';
        list.setAttribute('data-ly-uid', uidStr);
        list.setAttribute('data-ly-slicer-idx', key);
        (spec.options || []).forEach(function (opt) {
          var valStr = (opt && typeof opt === 'object' && opt.value !== undefined) ? String(opt.value) : String(opt);
          var lblStr = (opt && typeof opt === 'object' && opt.label != null) ? String(opt.label) : valStr;
          var label = document.createElement('label');
          var cb = document.createElement('input');
          cb.type = 'checkbox';
          cb.value = valStr;
          cb.setAttribute('data-ly-role', 'value');
          cb.dataset.lySlicer = key;
          cb.dataset.lyUid = uidStr;
          if (selected.indexOf(valStr) >= 0) cb.checked = true;
          var txt = document.createElement('span');
          txt.textContent = lblStr;
          label.appendChild(cb); label.appendChild(txt);
          list.appendChild(label);
        });
        body.appendChild(list);
      } else if (widget === 'dropdown') {
        var sel = document.createElement('select');
        sel.className = 'slicer-select';
        sel.setAttribute('data-ly-role', 'values');
        sel.setAttribute('data-ly-slicer', key);
        sel.setAttribute('data-ly-uid', uidStr);
        var all = document.createElement('option');
        all.value = ''; all.textContent = 'All';
        sel.appendChild(all);
        (spec.options || []).forEach(function (opt) {
          var valStr = (opt && typeof opt === 'object' && opt.value !== undefined) ? String(opt.value) : String(opt);
          var lblStr = (opt && typeof opt === 'object' && opt.label != null) ? String(opt.label) : valStr;
          var o = document.createElement('option');
          o.value = valStr;
          o.textContent = lblStr;
          if (selected.indexOf(valStr) >= 0) o.selected = true;
          sel.appendChild(o);
        });
        body.appendChild(sel);
      } else if (widget === 'slider') {
        /* A SLIDER IS ALWAYS <input type="range"> -- including for datetimes.
         *
         * This branch used to switch to type='date' whenever bounds_kind was
         * 'datetime', which is how a Control=slider over trans_date_trans_time
         * came out as two mm/dd/yyyy pickers: not draggable, not a slider, and
         * visually nothing like what "Control: slider" promises. The export
         * renderer was fixed for this; the canvas builds its own DOM in
         * JavaScript and still had the old behaviour.
         *
         * range only understands numbers, so a temporal slider runs on EPOCH
         * MILLISECONDS (the same trick the exporter uses) and echoes the two
         * ends as readable dates underneath. The value sent back to Python
         * stays ISO, so apply_selection needs no new date handling.
         */
        var dateRange = String(spec.bounds_kind || spec.kind_of_bounds || '').toLowerCase() === 'datetime';
        var loMin = spec.min, loMax = spec.max, loStep = spec.step, loVal = spec.low;
        var hiVal = spec.high, hiStep = spec.step;
        function _parseUtcMs(v) {
          if (v == null || v === '') return NaN;
          var s = String(v).trim();
          if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return Date.parse(s + 'T00:00:00Z');
          if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?(\.\d+)?$/.test(s)) {
            return Date.parse(s.replace(' ', 'T') + 'Z');
          }
          return Date.parse(s.replace(' ', 'T'));
        }
        if (dateRange) {
          loMin = (spec.min_ms != null) ? spec.min_ms : _parseUtcMs(spec.min);
          loMax = (spec.max_ms != null) ? spec.max_ms : _parseUtcMs(spec.max);
          loStep = (spec.step_ms != null) ? spec.step_ms : 86400000;
          hiStep = loStep;
          var loMs = spec.low_ms != null ? spec.low_ms : _parseUtcMs(spec.low);
          var hiMs = spec.high_ms != null ? spec.high_ms : _parseUtcMs(spec.high);
          loVal = (loMs === loMs) ? loMs : loMin;   /* NaN check */
          hiVal = (hiMs === hiMs) ? hiMs : loMax;
        }
        if (loMin == null || loMin === '' || !isFinite(Number(loMin))) loMin = 0;
        if (loMax == null || loMax === '' || !isFinite(Number(loMax))) loMax = 100;
        loMin = Number(loMin);
        loMax = Number(loMax);
        if (loMax <= loMin) loMax = loMin + 1;
        if (loStep == null || loStep === '' || !(Number(loStep) > 0)) loStep = 1;
        loStep = Number(loStep);
        if (hiStep == null || hiStep === '' || !(Number(hiStep) > 0)) hiStep = loStep;
        hiStep = Number(hiStep);
        if (!dateRange) {
          var _selArr = Array.isArray(selected) ? selected : [];
          if (loVal == null || loVal === '') loVal = (_selArr.length > 0 && _selArr[0] !== '') ? _selArr[0] : loMin;
          if (hiVal == null || hiVal === '') hiVal = (_selArr.length > 1 && _selArr[1] !== '') ? _selArr[1] : loMax;
          loVal = Math.max(loMin, Math.min(loMax, Number(loVal)));
          hiVal = Math.max(loVal, Math.min(loMax, Number(hiVal)));
        } else {
          if (loVal == null || loVal === '' || !isFinite(Number(loVal))) loVal = loMin;
          if (hiVal == null || hiVal === '' || !isFinite(Number(hiVal))) hiVal = loMax;
        }
        var lo = document.createElement('input');
        lo.className = 'slicer-select';
        lo.type = 'range'; lo.min = String(loMin); lo.max = String(loMax); lo.step = String(loStep);
        lo.setAttribute('data-ly-role', 'low'); lo.dataset.lySlicer = key; lo.dataset.lyUid = uidStr;
        if (dateRange) lo.dataset.lyEpoch = '1';
        lo.value = String(loVal);
        var hi = document.createElement('input');
        hi.className = 'slicer-select';
        hi.type = 'range'; hi.min = String(loMin); hi.max = String(loMax); hi.step = String(hiStep);
        hi.setAttribute('data-ly-role', 'high'); hi.dataset.lySlicer = key; hi.dataset.lyUid = uidStr;
        if (dateRange) hi.dataset.lyEpoch = '1';
        hi.value = String(hiVal);
        /* ONE echo line for both ends ("2019-01-01 \u2192 2020-06-21"), matching
         * the exporter. Two stacked sliders plus two separate labels needed
         * ~150px of card height, so on a normally-sized card the second handle
         * and its date were clipped out of view -- which reads as "there is
         * only one slider here" all over again. */
        function lyFmt(inp) {
          if (!inp.dataset.lyEpoch) return inp.value || '';
          var d = new Date(Number(inp.value));
          return isNaN(d.getTime()) ? String(inp.value) : d.toISOString().slice(0, 10);
        }
        var loL = document.createElement('output');
        loL.setAttribute('data-ly-role', 'low');
        var hiL = document.createElement('output');
        hiL.setAttribute('data-ly-role', 'high');
        /* ONE BOX PER END, ABOVE THE TRACK (the model-filter component). The single
         * "low -> high" echo underneath told you the two dates but not which
         * handle owned which, and it could not be edited. Each end now has its
         * own box sitting over the handle it belongs to, and both are real
         * <input type="date"> controls: type a date and the handle moves. */
        var loIn = document.createElement('input');
        loIn.type = dateRange ? 'date' : 'number';
        loIn.className = 'ly-range-date';
        loIn.setAttribute('data-ly-role', 'low-date');
        loIn.setAttribute('data-ly-range-date', uidStr);
        var hiIn = document.createElement('input');
        hiIn.type = dateRange ? 'date' : 'number';
        hiIn.className = 'ly-range-date';
        hiIn.setAttribute('data-ly-role', 'high-date');
        hiIn.setAttribute('data-ly-range-date', uidStr);
        var ends = document.createElement('div');
        ends.className = 'ly-range-ends';
        ends.setAttribute('data-ly-range-ends', uidStr);
        ends.appendChild(loIn);
        ends.appendChild(hiIn);
        /* Keep the hidden outputs: other code reads them. */
        loL.style.display = 'none';
        hiL.style.display = 'none';
        function lyIsoToMs(text) {
          if (!text) return null;
          var d = new Date(String(text) + 'T00:00:00Z');
          return isNaN(d.getTime()) ? null : d.getTime();
        }
        function lySync() {
          loL.textContent = lyFmt(lo);
          hiL.textContent = lyFmt(hi);
          if (document.activeElement !== loIn) loIn.value = lyFmt(lo);
          if (document.activeElement !== hiIn) hiIn.value = lyFmt(hi);
          dates.textContent = lyFmt(lo) + ' \u2192 ' + lyFmt(hi);
        }
        function lyParseBoxVal(raw) {
          if (dateRange) return lyIsoToMs(raw);
          if (raw == null || String(raw).trim() === '') return null;
          var n = Number(raw);
          return isFinite(n) ? n : null;
        }
        loIn.addEventListener('change', function () {
          var parsed = lyParseBoxVal(loIn.value);
          if (parsed == null) { lySync(); return; }
          var clamped = Math.max(loMin, Math.min(parsed, Number(hi.value)));
          lo.value = String(clamped);
          lySync(); lyPaintFill(); lyNotify();
        });
        hiIn.addEventListener('change', function () {
          var parsed = lyParseBoxVal(hiIn.value);
          if (parsed == null) { lySync(); return; }
          var clamped = Math.min(loMax, Math.max(parsed, Number(lo.value)));
          hi.value = String(clamped);
          lySync(); lyPaintFill(); lyNotify();
        });
        var dates = document.createElement('div');
        dates.className = 'ly-range-dates';
        dates.setAttribute('data-ly-range-dates', uidStr);
        dates.style.display = 'none';
        /* Stack the body: date boxes above, track below (the model-filter order).
         *
         * The canvas wraps a control in .slicer-controls, NOT .slicer-body
         * (that is the exporter's name). Looking only for .slicer-body found
         * nothing, so the stack modifier was never applied: the two boxes and
         * the track stayed in a ROW, the wrapper's intrinsic width -- two date
         * boxes plus a track -- refused to shrink, and the control spilled
         * straight out of the card. Both names are accepted now. */
        /* This control's own wrapper. The card is not attached yet, so there
         * is nothing to walk UP to from here -- the outer wrappers are marked
         * by stackRange() once the card is in the document. */
        if (body.classList) body.classList.add('ly-range-body');
        var rangeBox = document.createElement('div');
        rangeBox.className = 'ly-range';
        rangeBox.setAttribute('data-ly-range', uidStr);
        /* The selected span, painted between the two handles. The track itself
         * is .ly-range::before; the inputs draw no track of their own. */
        var fill = document.createElement('div');
        fill.className = 'ly-range-fill';
        rangeBox.appendChild(fill);
        rangeBox.appendChild(lo); rangeBox.appendChild(hi);

        /* Position the fill from the CURRENT thumb values. This is what makes
         * it read as one control with two ends instead of two sliders. */
        function lyPaintFill() {
          var a = Number(lo.value), b = Number(hi.value);
          var loEnd = Number(lo.min), hiEnd = Number(lo.max);
          var span = hiEnd - loEnd;
          if (!(span > 0) || !isFinite(a) || !isFinite(b)) {
            fill.style.left = '0%'; fill.style.width = '0%';
            return;
          }
          var p1 = Math.max(0, Math.min(1, (a - loEnd) / span));
          var p2 = Math.max(0, Math.min(1, (b - loEnd) / span));
          if (p2 < p1) { var t = p1; p1 = p2; p2 = t; }
          /* Join BALL CENTRE to BALL CENTRE, not box edge to box edge. A
           * native range thumb travels between inset and (width - inset),
           * where inset is half a thumb, so a percentage measured across the
           * whole box stops short of both handles. */
          var ins = (parseFloat(getComputedStyle(rangeBox)
            .getPropertyValue('--ly-range-thumb')) || 16) / 2;
          fill.style.left = 'calc(' + (p1 * 100) + '% + ' +
            ((0.5 - p1) * 2 * ins) + 'px)';
          fill.style.width = 'calc(' + ((p2 - p1) * 100) + '% - ' +
            ((p2 - p1) * 2 * ins) + 'px)';
          /* Keep the thumb the user is dragging on top when the two meet, so a
           * collapsed window can still be pulled back apart. */
          if (p1 === p2) {
            lo.style.zIndex = '4'; hi.style.zIndex = '3';
          } else {
            lo.style.zIndex = '2'; hi.style.zIndex = '3';
          }
        }
        /* Report the window to the app.
         *
         * This was CALLED but never DEFINED: typing a date ran lySync() and
         * lyPaintFill(), then died on a ReferenceError before anything was
         * sent -- so the boxes moved the handles and no chart ever filtered.
         * (It is only reachable by typing a date; dragging a handle dispatches
         * a real `input` event that wireSlicers already listens for, which is
         * why the defect hid for a whole round.)
         *
         * Rather than re-implement the bridge call, dispatch the very event the
         * drag path fires: one notification path, so the two cannot drift. */
        function lyNotify() {
          [lo, hi].forEach(function (el) {
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
          });
        }
        function lyClamp(which) {
          /* The handles are independent inputs, so dragging one past the other
           * produced an inverted window that every downstream comparison then
           * rejected -- silently selecting nothing. */
          if (Number(lo.value) > Number(hi.value)) {
            if (which === 'lo') lo.value = hi.value; else hi.value = lo.value;
          }
        }
        lo.addEventListener('input', function () { lyClamp('lo'); lySync(); lyPaintFill(); });
        hi.addEventListener('input', function () { lyClamp('hi'); lySync(); lyPaintFill(); });
        rangeBox.setAttribute('data-ly-paint', '1');
        rangeBox.__lyPaintFill = lyPaintFill;
        lySync();
        lyPaintFill();
        /* the model-filter order: the two date boxes ABOVE the track. */
        body.appendChild(ends);
        body.appendChild(rangeBox);
        body.appendChild(dates);
        /* The individual values stay in the DOM for tests and for anything
         * reading the card, but they are not laid out twice. */
        loL.style.display = 'none'; hiL.style.display = 'none';
        body.appendChild(loL); body.appendChild(hiL);
      } else if (widget === 'search') {
        var t = document.createElement('input');
        t.type = 'text'; t.className = 'slicer-search';
        t.placeholder = 'Search text, /regex/, or >100\u2026';
        t.autocomplete = 'off';
        t.setAttribute('data-ly-role', 'value');
        t.dataset.lySlicer = key;
        t.setAttribute('data-ly-uid', uidStr);
        t.value = spec.value || '';
        var dl = document.createElement('datalist');
        dl.id = 'ly-dl-' + uidStr;
        dl.setAttribute('data-ly-uid', uidStr);
        t.setAttribute('list', dl.id);
        (spec.options || []).forEach(function (opt) {
          var valStr = (opt && typeof opt === 'object' && opt.value !== undefined) ? String(opt.value) : String(opt);
          var doEl = document.createElement('option');
          doEl.value = valStr;
          dl.appendChild(doEl);
        });
        body.appendChild(t);
        body.appendChild(dl);
      } else if (widget === 'top_n') {
        var mode = document.createElement('select');
        mode.className = 'slicer-select';
        mode.setAttribute('data-ly-role', 'mode'); mode.dataset.lySlicer = key; mode.dataset.lyUid = uidStr;
        [['largest', 'Largest'], ['smallest', 'Smallest']].forEach(function (m) {
          var o = document.createElement('option');
          o.value = m[0]; o.textContent = m[1];
          if ((spec.mode || (spec.least ? 'smallest' : 'largest')) === m[0]) o.selected = true;
          mode.appendChild(o);
        });
        var n = document.createElement('input');
        n.className = 'slicer-select';
        n.type = 'number'; n.min = 1; n.max = 1000;
        n.setAttribute('data-ly-role', 'n'); n.dataset.lySlicer = key; n.dataset.lyUid = uidStr;
        n.value = String(spec.n != null ? spec.n : 5);
        body.appendChild(mode); body.appendChild(n);
      } else if (widget === 'date_range') {
        /* C: DATE RANGE. This branch did not exist.
         *
         * The canvas handled list / dropdown / slider / search / top_n and
         * had NO fallback, so a date_range slicer appended nothing to its
         * body and returned an EMPTY card. The card then stayed blank until a
         * full regeneration replaced the whole document with the exporter's
         * markup -- which is why "date filter still hasn't showing" turned
         * into "it shows a manual selector after 10 seconds of lag".
         *
         * Deliberately a DIFFERENT control from the slider: two date pickers
         * for exact days, matching the exporter's own date_range branch so the
         * canvas and the saved file are the same control.
         */
        var dMin = spec.min ? String(spec.min).slice(0, 10) : '';
        var dMax = spec.max ? String(spec.max).slice(0, 10) : '';
        var dLow = (spec.low != null && spec.low !== '') ? String(spec.low).slice(0, 10) : dMin;
        var dHigh = (spec.high != null && spec.high !== '') ? String(spec.high).slice(0, 10) : dMax;
        var dBox = document.createElement('div');
        dBox.className = 'ly-daterange';
        function lyDate(role, value) {
          var el = document.createElement('input');
          el.className = 'slicer-select';
          el.type = 'date';
          if (dMin) el.min = dMin;
          if (dMax) el.max = dMax;
          if (value) el.value = value;
          el.setAttribute('data-ly-role', role);
          el.dataset.lySlicer = key;
          el.dataset.lyUid = uidStr;
          return el;
        }
        var dLo = lyDate('low', dLow);
        var dSep = document.createElement('span');
        dSep.className = 'ly-daterange-sep';
        dSep.textContent = '\u2192';
        var dHi = lyDate('high', dHigh);
        /* Same inversion guard as the slider: a low after the high is a window
         * every downstream comparison rejects, i.e. silently selects nothing. */
        function lyDateClamp(which) {
          if (dLo.value && dHi.value && dLo.value > dHi.value) {
            if (which === 'lo') dLo.value = dHi.value; else dHi.value = dLo.value;
          }
        }
        dLo.addEventListener('change', function () { lyDateClamp('lo'); });
        dHi.addEventListener('change', function () { lyDateClamp('hi'); });
        dBox.appendChild(dLo); dBox.appendChild(dSep); dBox.appendChild(dHi);
        body.appendChild(dBox);
      }
      /* C: NEVER return an empty body. An unknown widget kind must still leave
       * the user something usable -- a blank card reads as a broken app and
       * gives no clue which part failed. */
      if (!body.childNodes.length) {
        var fallback = document.createElement('div');
        fallback.className = 'slicer-fallback';
        fallback.setAttribute('data-ly-slicer', key);
        fallback.setAttribute('data-ly-uid', uidStr);
        fallback.textContent = 'Unsupported control "' + widget + '"';
        body.appendChild(fallback);
      }
      return body;
    }

    slicers.forEach(function (slicer, index) {
      slicer = slicer || {};
      var key = String(index), uid = String(slicer.uid || ('slicer-' + key));
      var geom = geometry[key] || {}, card = host.querySelector(
        '.slicer-card[data-slicer="' + key + '"]');
      keep[key] = true;
      var defH = String(slicer.widget || 'list').toLowerCase() === 'list' ? 180 : 96;
      var isNewCard = !card;
      if (!card) {
        card = document.createElement('section');
        card.className = 'tile slicer-card ly-new';
        card.setAttribute('data-slicer', key);
        /* Apply geometry and foreground z-index BEFORE appending to the DOM so a
         * newly added slicer never flashes at (0,0) behind existing charts. */
        if (geom.x !== undefined) card.style.left = (Number(geom.x) * 100) + '%';
        if (geom.y !== undefined) card.style.top = Number(geom.y) + 'px';
        if (geom.w !== undefined) card.style.width = (Number(geom.w) * 100) + '%';
        card.style.height = (geom.h !== undefined ? Math.max(SLICER_MIN_H, Number(geom.h)) : defH) + 'px';
        card.style.zIndex = String(100 + index);
        var content = document.createElement('div');
        content.className = 'slicer';
        var head = document.createElement('div');
        head.className = 'slicer-head';
        var title = document.createElement('b');
        title.className = 'slicer-title';
        var clr = document.createElement('button');
        clr.type = 'button';
        clr.className = 'slicer-clear';
        clr.textContent = '\u21BA';
        clr.title = 'Clear selection';
        clr.setAttribute('aria-label', 'Clear filter');
        clr.setAttribute('data-ly-slicer', key);
        clr.setAttribute('data-ly-uid', uid);
        clr.setAttribute('data-ly-role', 'clear');
        head.appendChild(title);
        head.appendChild(clr);
        var body = document.createElement('div');
        body.className = 'slicer-body';
        var spec0 = slicer.spec && typeof slicer.spec === 'object' ? slicer.spec : {};
        var selected0 = Array.isArray(spec0.values) ? spec0.values : [];
        body.appendChild(controlFor(slicer, spec0, selected0, key));
        content.appendChild(head); content.appendChild(body);
        card.appendChild(content); host.appendChild(card);
        stackRange(body);
        decorate(card);
        setTimeout(function () { if (card && card.classList) card.classList.remove('ly-new'); }, 4200);
      }
      var spec = slicer.spec && typeof slicer.spec === 'object' ? slicer.spec : {};
      var widgetSignature = JSON.stringify([slicer.widget || 'list', slicer.column || '',
        uid, (spec.options || []).length, spec.min, spec.max, spec.step, spec.bounds_kind,
        spec.values || [], spec.low, spec.high, spec.value, spec.n, spec.mode, spec.least]);
      var existingBody = card.querySelector('.slicer-body');
      var structSig = JSON.stringify([slicer.widget || 'list', slicer.column || '', uid]);
      var structChanged = card.dataset.lyStructSignature !== structSig;
      var focusedInside = !!(document.activeElement && existingBody && existingBody.contains(document.activeElement));
      if (card.dataset.lyWidgetSignature !== widgetSignature && (structChanged || !focusedInside)) {
        if (existingBody) {
          while (existingBody.firstChild) existingBody.removeChild(existingBody.firstChild);
          existingBody.appendChild(controlFor(slicer, spec,
            Array.isArray(spec.values) ? spec.values : [], key));
          stackRange(existingBody);
        }
        card.dataset.lyWidgetSignature = widgetSignature;
        card.dataset.lyStructSignature = structSig;
      }
      if (!isNewCard) {
        if (geom.x !== undefined) card.style.left = (Number(geom.x) * 100) + '%';
        if (geom.y !== undefined) card.style.top = Number(geom.y) + 'px';
        if (geom.w !== undefined) card.style.width = (Number(geom.w) * 100) + '%';
        if (geom.h !== undefined) card.style.height = Math.max(SLICER_MIN_H, Number(geom.h)) + 'px';
        else if (!card.style.height) card.style.height = defH + 'px';
      }

      /* GROW TO FIT. A slicer body is not always one short control: a
       * two-handle range slider plus its date echo needs ~90px, and a card
       * pinned at 96px clipped the second handle and the dates -- which looked
       * exactly like "the slider is missing". Measure the real content and
       * take the larger of it and the requested geometry. */
      (function fitSlicerCard() {
        try {
          var box = card.querySelector('.slicer');
          if (!box) return;
          var need = 0, visible = 0;
          Array.prototype.forEach.call(box.children, function (child) {
            var r = child.getBoundingClientRect();
            if (r.height > 0 && getComputedStyle(child).position !== 'absolute') {
              need += r.height;
              visible += 1;
            }
          });
          if (!visible) return;
          var boxCs = getComputedStyle(box);
          need += parseFloat(boxCs.paddingTop || 0) + parseFloat(boxCs.paddingBottom || 0);
          need += parseFloat(boxCs.rowGap || 0) * Math.max(0, visible - 1);
          var cardCs = getComputedStyle(card);
          need += parseFloat(cardCs.paddingTop || 0) + parseFloat(cardCs.paddingBottom || 0) + 6;
          var current = card.getBoundingClientRect().height;
          if (need > current + 0.5) {
            card.style.height = Math.ceil(need) + 'px';
            card.setAttribute('data-ly-selfsize', '1');
          }
        } catch (e) {}
      })();

      var titleNode = card.querySelector('.slicer-title');
      var bodyNode = card.querySelector('.slicer-body');
      /* Per-slicer isolated appearance overrides (slicer.style). */
      var slicerStyle = slicer.style || {};
      var sLabelColor = slicerStyle.label_color || '';
      var sValueColor = slicerStyle.value_color || '';
      var sCardBg = slicerStyle.card_bg || '';
      var sBorderColor = slicerStyle.border_color || '';
      var sLabelSize = slicerStyle.label_size;
      var sValueSize = slicerStyle.value_size;
      var sRadius = slicerStyle.border_radius;
      var sLabelFont = String(slicerStyle.label_font || '').trim();
      var sLabelStyle = String(slicerStyle.label_font_style || '').trim().toLowerCase();
      var sLabelAlign = String(slicerStyle.label_align || '').trim().toLowerCase();
      var sValueFont = String(slicerStyle.value_font || '').trim();
      var sValueStyle = String(slicerStyle.value_font_style || '').trim().toLowerCase();
      var sListHoriz = String(slicerStyle.list_orientation || '').toLowerCase() === 'horizontal';
      var sBgImage = String(slicerStyle.bg_image || '').trim();
      var sBgOpacity = slicerStyle.bg_image_opacity;
      var bgOpFloat = (sBgOpacity !== undefined && sBgOpacity !== null && sBgOpacity !== '')
        ? Math.max(0, Math.min(1, Number(sBgOpacity) / 100)) : 1;

      if (sCardBg) { card.style.backgroundColor = sCardBg; card.setAttribute('data-ly-nostyle', '1'); card.setAttribute('data-ly-nostyle-bg', '1'); }
      else { card.style.backgroundColor = ''; card.removeAttribute('data-ly-nostyle'); card.removeAttribute('data-ly-nostyle-bg'); }
      card.style.backgroundImage = '';
      if (sBgImage) {
        card.style.setProperty('--tile-image', 'url("' + sBgImage.replace(/"/g, '\\"') + '")');
        card.style.setProperty('--tile-image-fit', '100% 100%');
        card.style.setProperty('--tile-image-repeat', 'no-repeat');
        card.style.setProperty('--tile-image-position', 'center');
        card.style.setProperty('--tile-image-opacity', String(bgOpFloat));
      } else {
        card.style.removeProperty('--tile-image');
        card.style.removeProperty('--tile-image-fit');
        card.style.removeProperty('--tile-image-repeat');
        card.style.removeProperty('--tile-image-position');
        card.style.removeProperty('--tile-image-opacity');
      }
      if (sBorderColor) { card.style.borderColor = sBorderColor; card.setAttribute('data-ly-nostyle-bd', '1'); }
      else { card.style.borderColor = ''; card.removeAttribute('data-ly-nostyle-bd'); }
      if (sRadius !== undefined && sRadius !== null && sRadius !== '') { card.style.borderRadius = Math.max(0, parseInt(sRadius, 10) || 0) + 'px'; card.setAttribute('data-ly-nostyle-radius', '1'); }
      else { card.style.borderRadius = ''; card.removeAttribute('data-ly-nostyle-radius'); }
      if (sValueColor) { card.style.color = sValueColor; card.setAttribute('data-ly-nostyle-color', '1'); }
      else { card.style.color = ''; card.removeAttribute('data-ly-nostyle-color'); }

      var listNode = card.querySelector('.slicer-list');
      if (listNode) {
        if (sListHoriz) listNode.classList.add('slicer-list-horizontal');
        else listNode.classList.remove('slicer-list-horizontal');
      }

      if (titleNode) {
        if (sLabelColor) { titleNode.style.color = sLabelColor; titleNode.setAttribute('data-ly-nostyle-color', '1'); }
        else { titleNode.style.color = ''; titleNode.removeAttribute('data-ly-nostyle-color'); }
        if (sLabelSize !== undefined && sLabelSize !== null && sLabelSize !== '') { titleNode.style.fontSize = Math.max(7, parseInt(sLabelSize, 10) || 13) + 'px'; titleNode.setAttribute('data-ly-nostyle-size', '1'); }
        else { titleNode.style.fontSize = ''; titleNode.removeAttribute('data-ly-nostyle-size'); }
        titleNode.style.fontFamily = sLabelFont || '';
        titleNode.style.fontWeight = sLabelStyle ? (sLabelStyle.indexOf('bold') >= 0 ? '700' : '400') : '';
        titleNode.style.fontStyle = sLabelStyle ? (sLabelStyle.indexOf('italic') >= 0 ? 'italic' : 'normal') : '';
        titleNode.style.textAlign = (sLabelAlign === 'left' || sLabelAlign === 'center' || sLabelAlign === 'right') ? sLabelAlign : '';
        titleNode.textContent = String(slicer.label || slicer.column || 'Filter');
      }
      if (bodyNode) {
        bodyNode.style.color = sValueColor || '';
        if (sValueSize !== undefined && sValueSize !== null && sValueSize !== '') { bodyNode.style.fontSize = Math.max(7, parseInt(sValueSize, 10) || 13) + 'px'; bodyNode.setAttribute('data-ly-nostyle-size', '1'); }
        else { bodyNode.style.fontSize = ''; bodyNode.removeAttribute('data-ly-nostyle-size'); }
        bodyNode.style.fontFamily = sValueFont || '';
        bodyNode.style.fontWeight = sValueStyle ? (sValueStyle.indexOf('bold') >= 0 ? '700' : '400') : '';
        bodyNode.style.fontStyle = sValueStyle ? (sValueStyle.indexOf('italic') >= 0 ? 'italic' : 'normal') : '';
      }
      Array.prototype.forEach.call(card.querySelectorAll('.slicer-select, .slicer-search'), function (ctrl) {
        if (sValueColor) { ctrl.style.color = sValueColor; ctrl.setAttribute('data-ly-nostyle-color', '1'); }
        else { ctrl.style.color = ''; ctrl.removeAttribute('data-ly-nostyle-color'); }
        if (sValueSize !== undefined && sValueSize !== null && sValueSize !== '') { ctrl.style.fontSize = Math.max(7, parseInt(sValueSize, 10) || 13) + 'px'; ctrl.setAttribute('data-ly-nostyle-size', '1'); }
        else { ctrl.style.fontSize = ''; ctrl.removeAttribute('data-ly-nostyle-size'); }
        ctrl.style.fontFamily = sValueFont || '';
        ctrl.style.fontWeight = sValueStyle ? (sValueStyle.indexOf('bold') >= 0 ? '700' : '400') : '';
        ctrl.style.fontStyle = sValueStyle ? (sValueStyle.indexOf('italic') >= 0 ? 'italic' : 'normal') : '';
      });
      Array.prototype.forEach.call(card.querySelectorAll('[data-ly-slicer="' + key + '"]'), function (ctrl) {
        ctrl.setAttribute('data-ly-uid', uid);
      });
    });
    /* Remove cards whose slicer was deleted, mirroring syncKpis -- without the
     * sweep the card lingered forever and its controls kept reporting events
     * for an index Python no longer had. */
    Array.prototype.forEach.call(host.querySelectorAll('.slicer-card[data-slicer]'),
      function (card) {
        if (!keep[String(card.getAttribute('data-slicer'))]) card.remove();
      });
    /* New cards need their controls wired exactly once (idempotent via the
     * dataset.lyWired flag), and the canvas height must grow when a slicer
     * sits lower than every chart. */
    wireSlicers();
    syncCanvasHeight(host);
  }

  /* Slicer controls report their own state back over the bridge. Each control
   * carries data-ly-slicer="{index}" and data-ly-role (values/value/low/
   * high/n); this collects the whole INDEX's state at once. A list slicer is
   * every CHECKED box, so a click reports the group, not the one box -- the
   * page's apply_selection replaces the selection, and sending one box would
   * read as "filter to just this". A slider is the low+high pair together
   * for the same reason: one handle alone would collapse the range.
   *
   * Idempotent via dataset.lyWired: cards() re-decorates after every render,
   * and wiring twice would emit two bridge calls per click.
   *
   * The flag spells "wired", deliberately NOT "slicer": the index lives in
   * data-ly-slicer, which QWebChannel exposes as dataset.lySlicer. Flagging
   * the element with dataset.lySlicer = '1' would overwrite the index with
   * the string '1', so every slicer on the board would report as slicer 1.
   *
   * The .slicer-body exclusion in the drag guard above is what lets these
   * fire at all: without it the pointerdown would start a move gesture and
   * the click would drag the card instead of ticking the box. */
  function wireSlicers() {
    Array.prototype.forEach.call(
      document.querySelectorAll('[data-ly-slicer]'), function (ctrl) {
      if (ctrl.dataset.lyWired) return;
      ctrl.dataset.lyWired = '1';
      var ev = (ctrl.tagName === 'SELECT' || ctrl.type === 'checkbox' ||
                ctrl.type === 'range' || ctrl.type === 'number' ||
                ctrl.type === 'date')
        ? 'change' : 'input';
      var timer = null;
      ctrl.addEventListener(ev, function () {
        if (!bridge || !bridge.slicerChanged) return;
        function send() {
          var card = ctrl.closest('.slicer-card');
          var scope = card || document;
          var idx = ctrl.dataset.lySlicer;
          var q = '[data-ly-slicer="' + idx + '"]';
          var payload = {};
          Array.prototype.forEach.call(
            scope.querySelectorAll(q), function (c) {
            var role = c.dataset.lyRole || 'value';
            if (c.type === 'checkbox') {
              if (c.checked) {
                (payload[role] = payload[role] || []).push(c.value);
              }
            } else if (c.tagName === 'SELECT') {
              // Single-select combo (All + one value). The empty All option
              // sends an empty list, which apply_selection reads as "no
              // constraint" -- the same as Clear. Multi-row listboxes are
              // gone; the list widget is the multi-pick affordance.
              var picked = [];
              if (c.value !== '' && c.value !== undefined) picked = [c.value];
              payload[role] = picked;
            } else if (c.dataset.lyEpoch) {
              /* Temporal slider: the handle carries epoch ms (the only thing
               * range can hold) but Python filters on the column's real
               * values, so convert straight back to an ISO timestamp. */
              var d = new Date(Number(c.value));
              payload[role] = isNaN(d.getTime())
                ? c.value
                : d.toISOString().slice(0, 19).replace('T', ' ');
            } else {
              payload[role] = c.value;
            }
          });
          try {
            var encoded = JSON.stringify(payload);
            var lastMap = window.__lyLastSlicerPayload || (window.__lyLastSlicerPayload = Object.create(null));
            if (lastMap[String(idx)] === encoded) return;
            lastMap[String(idx)] = encoded;
            bridge.slicerChanged(String(idx), encoded);
          } catch (e) {}
        }
        /* Debounce both typing (350ms) and discrete changes (60ms) so rapid
         * multi-slicer interactions never stall QtWebChannel synchronously. */
        if (timer) clearTimeout(timer);
        if (ctrl.type === 'text' || ctrl.type === 'search' || ctrl.type === undefined) {
          timer = setTimeout(send, 350);
        } else {
          timer = setTimeout(send, 60);
        }
      });
    });
    /* The in-card Clear <button> (type="button") fires a ``click``, which
     * the loop above never binds (it binds change/input only) -- so without
     * this the button is inert live, exactly as it was in the saved file.
     * Reset the visible controls and send empty constraints for every role;
     * apply_selection reads empty values/bounds/text as "no constraint". */
    Array.prototype.forEach.call(
      document.querySelectorAll('[data-ly-role="clear"]'), function (btn) {
      if (btn.dataset.lyWired) return;
      btn.dataset.lyWired = '1';
      btn.addEventListener('click', function () {
        if (!bridge || !bridge.slicerChanged) return;
        var card = btn.closest('.slicer-card');
        if (card) {
          Array.prototype.forEach.call(
            card.querySelectorAll('input[type="checkbox"]'),
            function (b) { b.checked = false; });
          var sel = card.querySelector('select.slicer-select');
          if (sel && sel.selectedIndex >= 0) sel.selectedIndex = 0;
          var srch = card.querySelector('input.slicer-search');
          if (srch) srch.value = '';
          Array.prototype.forEach.call(
            card.querySelectorAll('input[type="range"]'),
            function (r) {
              var role = r.getAttribute('data-ly-role');
              r.value = (role === 'high') ? r.max : r.min;
              try { r.dispatchEvent(new Event('input', { bubbles: true })); } catch (e) {}
            });
          Array.prototype.forEach.call(
            card.querySelectorAll('input[type="date"], .ly-range-date'),
            function (inp) {
              var role = inp.getAttribute('data-ly-role');
              var matchRole = (role === 'high-date') ? 'high' : 'low';
              var rng = card.querySelector('input[type="range"][data-ly-role="' + matchRole + '"]');
              if (rng) {
                var isEpoch = rng.getAttribute('data-ly-epoch') === '1' || inp.type === 'date';
                if (isEpoch) {
                  try { inp.value = new Date(Number(rng.value)).toISOString().slice(0, 10); } catch (e) {}
                } else {
                  inp.value = String(rng.value);
                }
              }
            });
        }
        try {
          if (window.__lytrizeDrawAll) window.__lytrizeDrawAll();
          bridge.slicerChanged(String(btn.dataset.lySlicer),
            JSON.stringify({ values: [], value: '', low: null, high: null }));
        } catch (e) {}
      });
    });
  }

  /* Notes are edited in place: while the board is being edited each chart
   * card's notes box is a contenteditable region, and the commit goes to
   * Python on blur (report_canvas._bridge.notesChanged), never on every
   * keystroke -- a half-typed sentence is not a layout event. Escape
   * reverts to the text the card had when focus landed.
   *
   * The notes box is EXCLUDED from the card's drag handling already (it has
   * a data-note guard in the free-canvas pointerdown filter), so this never
   * fights a drag. Contenteditable tracks the mode class: Preview leaves the
   * text selectable but not editable, so a stray click in preview mode does
   * not start editing. */
  function applyNotesEditable() {
    var on = document.body.classList.contains('ly-editing');
    document.querySelectorAll('.notes').forEach(function (note) {
      note.setAttribute('contenteditable', on ? 'true' : 'false');
      if (on) note.setAttribute('spellcheck', 'false');
    });
  }
  function wireNotes() {
    document.querySelectorAll('.notes').forEach(function (note) {
      /* Injected after page load? Handlers must not be double-bound. */
      if (note.__lyWired) return;
      note.__lyWired = true;
      var card = note.closest('.chart-card, .kpi-card, .title-card');
      var uid = card ? uidOf(card) : '';
      if (!uid) return;
      var start = note.textContent;
      note.addEventListener('focus', function () { start = note.textContent; });
      note.addEventListener('keydown', function (ev) {
        /* Typing must never nudge the card or trip the global keynav. */
        ev.stopPropagation();
        if (ev.key === 'Escape') { note.textContent = start; note.blur(); }
      });
      note.addEventListener('blur', function () {
        if (!bridge) return;
        var text = note.textContent;
        if (text === start) return;
        bridge.notesChanged(uid, text);
      });
    });
    applyNotesEditable();
  }

  var pendingPointer = null;
  document.addEventListener('pointermove', function (ev) {
    if (!drag && pendingPointer && pendingPointer.pointerId === ev.pointerId) {
      var dx = ev.clientX - pendingPointer.x, dy = ev.clientY - pendingPointer.y;
      if (dx * dx + dy * dy >= 25) {
        var p = pendingPointer; pendingPointer = null;
        var mode = p.edge ? 'resize' : 'move';
        var edge = p.edge;
        /* Corners naturally combine horizontal and vertical edges. */
        var rect = p.el.getBoundingClientRect();
        if (p.edge === 'topright') edge = 'topright';
        else if (p.edge === 'topleft') edge = 'topleft';
        else if (p.edge === 'bottomright') edge = 'bottomright';
        else if (p.edge === 'bottomleft') edge = 'bottomleft';
        begin(mode, edge)({currentTarget: p.el, target: p.eventTarget,
          clientX: p.x, clientY: p.y, pointerId: p.pointerId,
          preventDefault: function () {}, stopPropagation: function () {}});
        move(ev);
      }
    } else move(ev);
  });
  document.addEventListener('pointerup', function (ev) {
    if (pendingPointer && pendingPointer.pointerId === ev.pointerId) pendingPointer = null;
    end();
  });
  document.addEventListener('pointercancel', function (ev) {
    if (pendingPointer && pendingPointer.pointerId === ev.pointerId) pendingPointer = null;
    end();
  });
  document.addEventListener('keydown', keyNav);
  window.addEventListener('resize', clearGhost);

  /* Gaming mouse side buttons (Back=3 -> Undo, Forward=4 -> Redo) inside WebEngine. */
  function _handleMouseHistory(ev) {
    if (!ev || (ev.button !== 3 && ev.button !== 4)) return;
    ev.preventDefault();
    ev.stopPropagation();
    if (ev.type === 'mousedown' && bridge && bridge.actionRequested) {
      bridge.actionRequested('__history__', ev.button === 3 ? 'undo' : 'redo');
    }
  }
  document.addEventListener('mousedown', _handleMouseHistory, true);
  document.addEventListener('mouseup', _handleMouseHistory, true);
  document.addEventListener('auxclick', _handleMouseHistory, true);

  /* Instant in-place geometry restore for Undo/Redo (zero WebEngine reload). */
  window.__lytrizeApplyGeometryMap = function (geomMap) {
    if (!geomMap || typeof geomMap !== 'object') return false;
    var host = document.getElementById('board');
    if (!host) return false;
    cards().forEach(function (el) {
      var uid = uidOf(el);
      if (!uid) return;
      var g = geomMap[uid];
      if (!g && uid.indexOf('kpi:') === 0) g = geomMap[uid.slice(4)];
      if (!g || typeof g !== 'object') return;
      if (FREE) {
        var next = {
          x: Number(g.x || 0),
          y: Number(g.y || 0),
          w: Number(g.w || 0.5),
          h: Number(g.h || floorFor(el))
        };
        clampGeom(next, el);
        applyGeom(el, next);
        refit(el);
      }
    });
    syncCanvasHeight(host);
    return true;
  };

  /* Exposed for the in-app injector: a chart generated while the board is
   * on screen is inserted as a finished card, and only then needs the edit
   * chrome (selection ring, grip, bar) and the note wiring. Keeps
   * decorate() single-sourced -- the same code paths the initial document
   * uses. */
  window.__lytrizeDecorateCard = function (el) { if (el) decorate(el); };
  window.__lytrizeWireNotes = wireNotes;
  window.__lytrizeWireSlicers = wireSlicers;
  window.__lytrizeSyncHeight = function () {
    syncCanvasHeight(document.querySelector('.ly-canvas, .grid'));
  };

  /* Called from Python. Switching modes is ONE class toggle: the report DOM
   * underneath is untouched, so Edit and Preview are the same document. */
  window.lySetEditing = function (on) {
    document.body.classList.toggle('ly-editing', !!on);
    document.body.classList.toggle('ly-free', FREE);
    document.body.classList.toggle('ly-grid-editing', !FREE);
    applyNotesEditable();
    if (!on) { clearGhost(); select(null); }
  };
  window.lyEditMode = function () {
    return document.body.classList.contains('ly-editing');
  };

  /* The mode classes are set HERE as well as in lySetEditing: the document is
   * emitted already in edit mode, so before the first call from Python the body
   * would have .ly-editing but not .ly-free, and every free-canvas rule would be
   * switched off -- the board would look uneditable until something toggled the
   * mode. */
  document.body.classList.toggle('ly-free', FREE);
  document.body.classList.toggle('ly-grid-editing', !FREE);

  cards().forEach(decorate);
  wireNotes();
  wireSlicers();

  if (typeof QWebChannel !== 'undefined') {
    new QWebChannel(qt.webChannelTransport, function (channel) {
      /* Assign the GLOBAL as well as the local. Every handler above closes over
       * the IIFE-local `bridge`, which is all the editor needs -- but leaving
       * the global unset makes a connected-but-working bridge
       * indistinguishable from a dead one, which is exactly the wrong answer
       * to give anyone (or any test) diagnosing this. It also diverges from
       * the chart shell, which publishes window.bridge. */
      window.bridge = bridge = channel.objects.bridge;
      if (bridge && bridge.editingReady) bridge.editingReady();
    });
  }
})();
</script>
"""


def _accent_variants(accent: str) -> dict[str, str]:
    """Pre-compute translucent accent shades for the glow effect.

    Uses 8-digit hex when the accent is hex (rgb expanded if needed); falls back
    to color-mix for anything else Qt WebEngine (Chromium) handles natively.
    """
    def with_alpha(alpha: str) -> str:
        a = accent.lstrip("#")
        if len(a) == 3:
            a = "".join(ch * 2 for ch in a)
        if len(a) == 6:
            try:
                int(a, 16)
                return "#" + a + alpha
            except ValueError:
                pass
        return f"color-mix(in srgb, {accent} {int(alpha, 16) * 100 // 255}%, transparent)"

    # The overlap red is deliberately NOT theme-derived: it has to read as
    # "danger" on every accent and on light and dark cards alike.
    overlap = {
        "__OVERLAP__": "#ef4444",
        "__OVERLAP_SOFT__": "#ef444466",
        "__OVERLAP_STRONG__": "#ef4444a8",
        "__OVERLAP_INNER__": "#ef444433",
        "__OVERLAP_INNER2__": "#ef444444",
    }
    return {
        "__GLOW_SOFT__": with_alpha("66"),
        "__GLOW_STRONG__": with_alpha("8c"),
        "__GLOW_INNER__": with_alpha("33"),
        "__GLOW_INNER2__": with_alpha("44"),
        **overlap,
    }


# The two-handle range block on a slicer card. The exporter's stylesheet has
# these classes; the canvas did not, so the handles stacked with no spacing and
# the date echo had no room. Kept here so the preview and the file match.
_EDITOR_RANGE_CSS = """
/* ONE TRACK, TWO HANDLES.
 *
 * This used to be `flex-direction: column`: the two range inputs stacked as two
 * full-width tracks, one above the other, each with its own thumb. The user read
 * that -- correctly -- as "a single slider ... double slider?", which is not what
 * a date RANGE is. Both inputs are now stacked in the SAME box and track, and
 * only the thumbs take pointer events, so it looks and behaves like one control
 * with a handle at each end.
 *
 * The track itself is a separate element (drawn by the .ly-range-fill child)
 * because two overlaid <input type="range"> still paint two native tracks; this
 * hides them (background: transparent) and draws one. */
.ly-range-body {
  /* The power-bi layout stacks: date boxes, then the track. The shared
   * .slicer-body is a flex ROW, so without this the boxes sat beside
   * the track and wrapped their own text. */
  flex-direction: column; align-items: stretch; overflow: visible;
  /* A width:auto flex item's minimum is its CONTENT's width, and two date
   * boxes plus a track is wider than a normal slicer card. Without min-width:0
   * the stacked control simply declines to shrink and overflows the tile. */
  min-width: 0; max-width: 100%;
}
.ly-range-ends {
  display: flex; gap: 8px; margin: 0 0 2px; flex: 0 0 auto;
}
.ly-range-ends .ly-range-date {
  flex: 1 1 0; min-width: 0; font: inherit; font-size: 11px;
  font-variant-numeric: tabular-nums; padding: 2px 5px; border-radius: 5px;
  border: 1px solid var(--ly-range-border, rgba(148, 163, 184, 0.55));
  background: var(--ly-range-box, transparent); color: inherit;
  text-align: center; box-sizing: border-box; height: 22px;
}
.ly-range-ends .ly-range-date:focus {
  outline: none; border-color: var(--ly-range-accent, __ACCENT__);
}
/* A narrow card leaves each box about 70px, and the native date input spends
 * roughly a third of that on the calendar button -- the year was cut off
 * ("01/01/2"). When the box cannot hold a full date, drop the button and
 * tighten: the field is still typeable, and `change` still moves the handle. */
.ly-range-ends .ly-range-date.ly-range-date-tight {
  padding: 2px 2px; font-size: 10px;
}
.ly-range-ends .ly-range-date.ly-range-date-tight::-webkit-calendar-picker-indicator {
  display: none;
}
/* The hint that this is a date control, once the button is gone. */
.ly-range-ends .ly-range-date.ly-range-date-tight:hover {
  border-color: var(--ly-range-accent, __ACCENT__);
}
.ly-range {
  position: relative; --ly-range-h: 24px; --ly-range-thumb: 16px;
  height: var(--ly-range-h); display: block; margin: 6px 0 2px;
  width: 100%; max-width: 100%; box-sizing: border-box;
  /* A flex child with no flex basis is allowed to SHRINK, and inside a
   * 90px card the two date boxes took the room the track needed -- the
   * track came out 19px tall with the handles clipped by its own
   * overflow. The track is a fixed-height control, not elastic. */
  flex: 0 0 auto; min-height: var(--ly-range-h);
}
/* The single visible track. */
.ly-range::before {
  content: ""; position: absolute; left: 0; right: 0; top: 50%;
  height: 3px; margin-top: -1.5px; border-radius: 3px;
  background: var(--ly-range-track, rgba(148, 163, 184, 0.45));
}
/* The SELECTED span between the two handles. Its width/offset are set by the
 * builder, so it follows the thumbs as they move. */
.ly-range-fill {
  position: absolute; top: 50%; height: 4px; margin-top: -2px;
  border-radius: 4px; background: var(--ly-range-accent, __ACCENT__);
  pointer-events: none;
}
/* Both inputs occupy the same box; only the thumbs are hit-testable. */
.ly-range input[type="range"] {
  position: absolute; left: 0; top: 0; width: 100%; height: var(--ly-range-h);
  /* A shared `input` rule adds 5px padding and a 1px border, which made this
   * box 30px tall inside a 24px track and pushed the thumb centre 3px below
   * the line it is supposed to sit on. */
  margin: 0; padding: 0; border: 0; min-height: 0; box-sizing: border-box;
  background: transparent; -webkit-appearance: none;
  appearance: none; pointer-events: none;
}
.ly-range input[type="range"]::-webkit-slider-runnable-track {
  background: transparent; border: none; height: var(--ly-range-h);
}
.ly-range input[type="range"]::-moz-range-track {
  background: transparent; border: none; height: var(--ly-range-h);
}
.ly-range input[type="range"]::-webkit-slider-thumb {
  -webkit-appearance: none; appearance: none; pointer-events: auto;
  /* Dead centre of the track, by construction: the input box IS the track
   * height, and the thumb is parked halfway down the leftover space. It used
   * to be 18px with margin-top: 3px inside a 22px box while the line was
   * drawn at the box's 50% -- every ball sat a few px BELOW its own line. */
  /* The thumb's margin is measured from the TOP of the runnable track, and
   * Chrome does NOT centre it there: with margin-top:0 the ball sat 4px ABOVE
   * the line (measured on painted pixels: ball span 9-20, line 17-20). Park it
   * by arithmetic instead -- (track - thumb)/2 -- so it is centred by
   * construction whatever the track height becomes. */
  width: var(--ly-range-thumb); height: var(--ly-range-thumb); border-radius: 50%;
  margin-top: calc((var(--ly-range-h) - var(--ly-range-thumb)) / 2);
  background: var(--ly-range-accent, __ACCENT__); border: 2px solid #fff;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.35); cursor: grab;
}
.ly-range input[type="range"]::-moz-range-thumb {
  pointer-events: auto; width: var(--ly-range-thumb); height: var(--ly-range-thumb);
  border-radius: 50%;
  background: var(--ly-range-accent, __ACCENT__); border: 2px solid #fff;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.35); cursor: grab;
}
/* The low handle must sit ABOVE the high one so it stays grabbable when the two
 * meet at the left end; the high handle needs its own stacking when they meet at
 * the right. z-index is nudged by the builder as the window narrows. */
.ly-range input[type="range"][data-ly-role="low"] { z-index: 2; }
.ly-range input[type="range"][data-ly-role="high"] { z-index: 3; }
.ly-range-dates { font-size: 11px; opacity: 0.78; margin-top: 4px;
  font-variant-numeric: tabular-nums; white-space: nowrap; }
"""


def editor_css(accent: str = "#6163df") -> str:
    """The overlay CSS, with the accent substituted in.

    The accent comes from the theme rather than being hard-coded, so the grips
    and selection outline belong to the report the user actually chose.
    """
    safe = str(accent or "#6163df").strip() or "#6163df"
    # _EDITOR_RANGE_CSS must be substituted TOO -- it is appended after the
    # EDITOR_CSS replacement, so its __ACCENT__ token used to reach the browser
    # verbatim and the range accent simply did not apply.
    range_css = _EDITOR_RANGE_CSS.replace("__ACCENT__", safe)
    css = EDITOR_CSS.replace("__ACCENT__", safe) + range_css
    for token, value in _accent_variants(safe).items():
        css = css.replace(token, value)
    return css


def editor_js(cols: int = 2, gap: int = 24, mode: str = "free") -> str:
    """The editor JS, with the layout numbers and mode substituted in.

    ``mode`` selects which gesture maths the overlay uses. ``"free"`` is the
    pixel canvas the app edits in; ``"grid"`` is the older cell-based path,
    kept only so a session saved before the free canvas can still be opened and
    rearranged.

    Substituted with ``str.replace`` rather than ``%``/``.format`` because the
    script is full of braces that every other formatting mechanism would either
    choke on or require doubling.
    """
    safe_mode = "grid" if str(mode or "free").lower() == "grid" else "free"
    js = EDITOR_JS
    if safe_mode == "free":
        # Remove the grid-only regions outright rather than shipping them
        # unreachable. Dead snapping maths sitting in the free bundle is a trap:
        # it reads as active, it is what made the cell-rounding behaviour look
        # intentional, and the next edit that reaches it silently brings the grid
        # back. Anything the free build needs is written outside the markers.
        while GRID_BEGIN in js:
            head, rest = js.split(GRID_BEGIN, 1)
            if GRID_END not in rest:
                # An unterminated marker means the source was edited badly.
                # Leaving the region in beats deleting the rest of the script.
                js = head + GRID_BEGIN + rest
                break
            _, tail = rest.split(GRID_END, 1)
            js = head + tail
    return (js
            .replace("__COLS__", str(int(cols)))
            .replace("__GAP__", str(int(gap)))
            .replace("__MODE__", safe_mode))


def injection_js(fragments) -> str:
    """JavaScript that inserts chart fragments into a live canvas document.

    *fragments* are the dicts produced by
    ``echarts_export.chart_fragments_for_injection`` -- each carries the
    ``<section>`` markup, the chart-models key, the model itself and the uid.
    The script appends each card, registers its model with the chart runtime
    (``__lytrizeRegisterModel``) and the live-filter worker
    (``__lytrizeAddModel``), draws it, decorates it with the editor chrome
    and briefly flashes the glow border so the arrival reads as an event.

    Any failure removes the inserted cards and asks Python -- via the same
    bridge the per-card toolbar uses -- to rebuild the board, so a botched
    injection can never leave a torn canvas behind.
    """
    payload = _json.dumps(fragments, ensure_ascii=False)
    return (
        "(function(fragments){\n"
        "  var added=[];\n"
        "  try {\n"
        "    var board=document.getElementById('board');\n"
        "    if(!board) throw new Error('board missing');\n"
        "    fragments.forEach(function(f){\n"
        "      var tmp=document.createElement('div');\n"
        "      tmp.innerHTML=f.html;\n"
        "      var card=tmp.firstElementChild;\n"
        "      if(!card) throw new Error('fragment has no card');\n"
        "      board.appendChild(card);\n"
        "      added.push(card);\n"
        "      if(f.model){\n"
        "        if(window.__lytrizeRegisterModel) window.__lytrizeRegisterModel(f.key, f.model, true);\n"
        "        if(window.__lytrizeAddModel) window.__lytrizeAddModel(f.key, f.model);\n"
        "        if(window.__lytrizeDrawChart) window.__lytrizeDrawChart(f.key);\n"
        "      }\n"
        "    });\n"
        "    if(window.__lytrizeCommitModels) window.__lytrizeCommitModels();\n"
        "    added.forEach(function(card){\n"
        "      if(window.__lytrizeDecorateCard) window.__lytrizeDecorateCard(card);\n"
        "    });\n"
        "    if(window.__lytrizeWireNotes) window.__lytrizeWireNotes();\n"
        "    if(window.__lytrizeSyncHeight) window.__lytrizeSyncHeight();\n"
        "    added.forEach(function(card){\n"
        "      card.classList.add('ly-working');\n"
        "      setTimeout(function(){ card.classList.remove('ly-working'); }, 1500);\n"
        "    });\n"
        "    /* Re-apply an active slicer selection over the newly added chart(s) without redrawing idle charts. */\n"
        "    if(window.__lytrizeSyncSelectionIfActive) window.__lytrizeSyncSelectionIfActive();\n"
        "    else if(window.__lytrizeHasActiveSlicers && window.__lytrizeHasActiveSlicers() && window.__lytrizeDrawAll) window.__lytrizeDrawAll();\n"
        "    return fragments.length;\n"
        "  } catch (error) {\n"
        "    added.forEach(function(card){ if(card.parentNode) card.parentNode.removeChild(card); });\n"
        "    try { if(window.bridge && window.bridge.actionRequested)\n"
        "      window.bridge.actionRequested('__injection__', 'failed'); } catch (e) {}\n"
        "    return -1;\n"
        "  }\n"
        "})(" + payload + ");"
    )


def timestamp_toggle_js(tile_html: str) -> str:
    """JavaScript that adds, replaces or removes the timestamp CARD in place.

    E: toggling "Show report timestamp" used to call _schedule_regen(), which
    rebuilds the ENTIRE document. That a) discarded every card's in-page state,
    so ticking one checkbox reset the whole canvas, and b) took as long as a
    full export. The timestamp is one independent card, so it is spliced in or
    removed like any other single card.

    *tile_html* is the card's markup, or an empty string to remove it.
    """
    payload = _json.dumps(str(tile_html or ""), ensure_ascii=False)
    return (
        "(function(html){\n"
        "  try {\n"
        "    var board = document.getElementById('board');\n"
        "    if (!board) return -1;\n"
        "    var UID = '__timestamp__';\n"
        "    /* Remove any existing timestamp card first, so this is idempotent\n"
        "     * and a re-toggle can never stack duplicates. */\n"
        "    Array.prototype.slice.call(board.querySelectorAll('[data-uid]'))\n"
        "      .forEach(function(card){\n"
        "        if (card.getAttribute('data-uid') === UID && card.parentNode) {\n"
        "          card.parentNode.removeChild(card);\n"
        "        }\n"
        "      });\n"
        "    if (!html) {\n"
        "      if (window.__lytrizeSyncHeight) window.__lytrizeSyncHeight();\n"
        "      return 0;\n"
        "    }\n"
        "    var tmp = document.createElement('div');\n"
        "    tmp.innerHTML = html;\n"
        "    var card = tmp.firstElementChild;\n"
        "    if (!card) return -2;\n"
        "    if (!card.getAttribute('data-uid')) card.setAttribute('data-uid', UID);\n"
        "    board.appendChild(card);\n"
        "    if (window.__lytrizeDecorateCard) window.__lytrizeDecorateCard(card);\n"
        "    if (window.__lytrizeSyncHeight) window.__lytrizeSyncHeight();\n"
        "    return 1;\n"
        "  } catch (error) {\n"
        "    /* Ask Python to fall back to a full rebuild rather than leaving a\n"
        "     * half-applied toggle on screen. */\n"
        "    try { if (window.bridge && window.bridge.actionRequested)\n"
        "      window.bridge.actionRequested('__timestamp__', 'failed'); } catch (e) {}\n"
        "    return -1;\n"
        "  }\n"
        "})(" + payload + ");"
    )


def removal_js(uids: list[str]) -> str:
    """JavaScript that removes deleted chart cards from the live canvas in-place.

    Disposes ECharts instances, disconnects ResizeObservers, removes the DOM
    nodes, drops the models from the live-filter worker, and re-syncs the
    canvas height -- all in <5ms without reloading the QWebEngineView.
    """
    payload = _json.dumps([str(u) for u in (uids or []) if u], ensure_ascii=False)
    return (
        "(function(uids){\n"
        "  try {\n"
        "    var board=document.getElementById('board');\n"
        "    if(!board) return 0;\n"
        "    var removedKeys=[], removedCount=0;\n"
        "    uids.forEach(function(uid){\n"
        "      Array.prototype.slice.call(board.querySelectorAll('.chart-card[data-uid]')).forEach(function(card){\n"
        "        if(card.getAttribute('data-uid') !== String(uid)) return;\n"
        "        var ch=card.querySelector('.chart[id^=\"chart-\"], .table-wrap[id^=\"table-\"]');\n"
        "        if(ch && ch.id){\n"
        "          var k=ch.id.replace(/^(chart-|table-)/, '');\n"
        "          if(k){\n"
        "            removedKeys.push(k);\n"
        "            if(window.__lytrizeRemoveChart) window.__lytrizeRemoveChart(k);\n"
        "          }\n"
        "        }\n"
        "        if(card.parentNode) card.parentNode.removeChild(card);\n"
        "        removedCount++;\n"
        "      });\n"
        "    });\n"
        "    if(removedKeys.length && window.__lytrizeRemoveWorkerModels){\n"
        "      window.__lytrizeRemoveWorkerModels(removedKeys);\n"
        "    }\n"
        "    if(window.__lytrizeSyncHeight) window.__lytrizeSyncHeight();\n"
        "    return removedCount;\n"
        "  } catch(e) { return -1; }\n"
        "})(" + payload + ");"
    )


def update_charts_js(fragments: list[dict]) -> str:
    """JavaScript that updates modified chart cards in-place without reloading.

    Preserves the live card geometry on screen, disposes the old ECharts
    instance, swaps the card DOM + model, re-decorates editor handles, and
    re-applies any active slicer filter.
    """
    payload = _json.dumps(fragments or [], ensure_ascii=False)
    return (
        "(function(fragments){\n"
        "  try {\n"
        "    var board=document.getElementById('board');\n"
        "    if(!board) throw new Error('board missing');\n"
        "    var oldKeys=[], updatedCards=[];\n"
        "    fragments.forEach(function(f){\n"
        "      var existing=null;\n"
        "      Array.prototype.slice.call(board.querySelectorAll('.chart-card[data-uid]')).forEach(function(c){\n"
        "        if(c.getAttribute('data-uid') === String(f.uid)) existing=c;\n"
        "      });\n"
        "      var tmp=document.createElement('div');\n"
        "      tmp.innerHTML=f.html;\n"
        "      var nextCard=tmp.firstElementChild;\n"
        "      if(!nextCard) return;\n"
        "      if(existing){\n"
        "        if(existing.style.left) nextCard.style.left=existing.style.left;\n"
        "        if(existing.style.top) nextCard.style.top=existing.style.top;\n"
        "        if(existing.style.width) nextCard.style.width=existing.style.width;\n"
        "        if(existing.style.height) nextCard.style.height=existing.style.height;\n"
        "        var oldCh=existing.querySelector('.chart[id^=\"chart-\"], .table-model[id^=\"table-\"], .table-wrap[id^=\"table-\"]');\n"
        "        if(oldCh && oldCh.id){\n"
        "          var ok=oldCh.id.replace(/^(chart-|table-)/, '');\n"
        "          if(ok){\n"
        "            if(window.__lytrizeRemoveChart) window.__lytrizeRemoveChart(ok);\n"
        "            if(ok !== f.key) oldKeys.push(ok);\n"
        "          }\n"
        "        }\n"
        "        board.replaceChild(nextCard, existing);\n"
        "      } else {\n"
        "        board.appendChild(nextCard);\n"
        "      }\n"
        "      Array.prototype.slice.call(nextCard.querySelectorAll('script')).forEach(function(sc){\n"
        "        var ns=document.createElement('script');\n"
        "        ns.textContent=sc.textContent||'';\n"
        "        if(sc.parentNode) sc.parentNode.replaceChild(ns, sc);\n"
        "      });\n"
        "      updatedCards.push(nextCard);\n"
        "      if(f.model){\n"
        "        if(window.__lytrizeRegisterModel) window.__lytrizeRegisterModel(f.key, f.model, true);\n"
        "        if(window.__lytrizeAddModel) window.__lytrizeAddModel(f.key, f.model);\n"
        "        if(window.__lytrizeDrawChart) window.__lytrizeDrawChart(f.key);\n"
        "      }\n"
        "    });\n"
        "    if(window.__lytrizeCommitModels) window.__lytrizeCommitModels();\n"
        "    if(oldKeys.length && window.__lytrizeRemoveWorkerModels){\n"
        "      window.__lytrizeRemoveWorkerModels(oldKeys);\n"
        "    }\n"
        "    updatedCards.forEach(function(card){\n"
        "      if(window.__lytrizeDecorateCard) window.__lytrizeDecorateCard(card);\n"
        "    });\n"
        "    if(window.__lytrizeWireNotes) window.__lytrizeWireNotes();\n"
        "    if(window.__lytrizeSyncHeight) window.__lytrizeSyncHeight();\n"
        "    if(window.__lytrizeSyncSelectionIfActive) window.__lytrizeSyncSelectionIfActive();\n"
        "    else if(window.__lytrizeHasActiveSlicers && window.__lytrizeHasActiveSlicers() && window.__lytrizeDrawAll) window.__lytrizeDrawAll();\n"
        "    return updatedCards.length;\n"
        "  } catch(error) {\n"
        "    try { if(window.bridge && window.bridge.actionRequested)\n"
        "      window.bridge.actionRequested('__injection__', 'failed'); } catch (e) {}\n"
        "    return -1;\n"
        "  }\n"
        "})(" + payload + ");"
    )

