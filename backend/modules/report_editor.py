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
.ly-editing.ly-grid-editing .title-card { position: relative; }
.ly-editing .grid, .ly-editing .ly-canvas { position: relative; }

/* On the free canvas the whole card is a drag handle. A window manager lets you
   grab a window anywhere, not only on a 26px title strip -- and on a dashboard
   the plot fills the card, so there is no strip to grab. The card body itself
   moves. The title card is included: it is a card like any other, so it moves
   and resizes like any other. */
.ly-editing.ly-free .chart-card,
.ly-editing.ly-free .kpi-card,
.ly-editing.ly-free .slicer-card,
.ly-editing.ly-free .title-card { cursor: grab; }
.ly-editing.ly-grid-editing .ly-grip { cursor: grab; }

/* A dashed cell outline shows the snap target BEFORE the drop, so a drag is a
   decision rather than a guess. */
.ly-ghost { position: absolute; pointer-events: none; display: none;
  border: 2px dashed __ACCENT__; border-radius: 8px;
  background: __ACCENT__22; z-index: 40; }
.ly-ghost.on { display: block; }

/* Selection outline sits on the card so it draws above the plot. */
.ly-sel { position: absolute; inset: -2px; pointer-events: none; display: none;
  border: 2px solid __ACCENT__; border-radius: 10px; z-index: 30; }
.ly-selected > .ly-sel { display: block; }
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
/* Hovering a resizable edge brightens the card's own border slightly, so the
   invisible resize zones can be discovered without any permanent chrome. */
.ly-editing.ly-free .chart-card:hover,
.ly-editing.ly-free .kpi-card:hover,
.ly-editing.ly-free .slicer-card:hover,
.ly-editing.ly-free .title-card:hover { border-color: __ACCENT__; }

/* No clearance offsets are needed for persistent handles any more: the only
   overlay chrome is the hover toolbar at the top-right corner (which does not
   overlap centred content) and the gesture-time .ly-working glow. Preview
   and the saved file never carried these offsets, so editing and the export
   now agree on KPI and slicer spacing. */

/* Hover toolbar, mirroring the Qt card's on-hover action bar. */
.ly-bar { position: absolute; top: 4px; right: 4px; display: none;
  gap: 3px; z-index: 35; }
.ly-editing .ly-bar { display: flex; }
.ly-btn { border: none; cursor: pointer; width: 22px; height: 22px;
  border-radius: 5px; background: __ACCENT__; color: #fff;
  font-size: 12px; line-height: 1; padding: 0; }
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
  var bridge = null;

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
      '.slicer-card[data-slicer]'));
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
      '.slicer-card[data-slicer]'), function (el) {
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
    var w = Math.max(MIN_W, Math.min(1, g.w));
    g.w = w;
    g.x = Math.max(0, Math.min(g.x, 1 - w));
    g.y = Math.max(0, g.y);
    var minH = (el && uidOf(el) === '__title__') ? TITLE_MIN_H : (el && el.classList && el.classList.contains('slicer-card')) ? SLICER_MIN_H : MIN_H;
    g.h = Math.max(minH, g.h);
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
    var tiles = document.querySelectorAll('.tile');
    for (var i = 0; i < tiles.length; i++) {
      var t = tiles[i];
      if (t === el) continue;
      var b = t.getBoundingClientRect();
      if (b.width <= 0 || b.height <= 0) continue;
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

  function select(el) {
    Array.prototype.forEach.call(document.querySelectorAll('.ly-selected'), function (n) {
      n.classList.remove('ly-selected');
    });
    if (el) { el.classList.add('ly-selected'); if (el.focus) el.focus(); }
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
        '.chart-card, .kpi-card, .slicer-card, .title-card');
      if (!card) return;
      ev.preventDefault();
      ev.stopPropagation();
      select(card);
      var r = card.getBoundingClientRect();
      try { ev.currentTarget.setPointerCapture(ev.pointerId); } catch (e) {}
      drag = {mode: mode, edge: edge, el: card, start: readGeom(card),
              grabX: ev.clientX, grabY: ev.clientY,
              originX: r.left, originY: r.top, pending: null};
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
      var c = canvasSize(el);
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
        var minH = (el && uidOf(el) === '__title__') ? TITLE_MIN_H : (el && el.classList && el.classList.contains('slicer-card')) ? SLICER_MIN_H : MIN_H;
        if (edge.indexOf('left') >= 0) {
          var fixedRight = drag.start.x + drag.start.w;
          g.w = Math.max(MIN_W, Math.min(fixedRight, g.w));
          g.x = fixedRight - g.w;
        } else if (edge.indexOf('right') >= 0) {
          g.x = drag.start.x;
          g.w = Math.max(MIN_W, Math.min(1 - g.x, g.w));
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
    writeGeom(el, g);
    refit(el);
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
   * affordance Power BI and Tableau both provide for aligned placement. */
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
        Array.prototype.forEach.call(el.querySelectorAll('input[type="text"], input.slicer-search'), function (inp) {
          inp.value = '';
          inp.dispatchEvent(new Event('input', {bubbles: true}));
          inp.dispatchEvent(new Event('change', {bubbles: true}));
        });
        Array.prototype.forEach.call(el.querySelectorAll('input[type="range"], input[type="date"]'), function (inp) {
          var role = inp.getAttribute('data-ly-role');
          if (inp.type === 'date') inp.value = '';
          else if (role === 'low' && inp.min !== '') inp.value = inp.min;
          else if (role === 'high' && inp.max !== '') inp.value = inp.max;
          inp.dispatchEvent(new Event('input', {bubbles: true}));
          inp.dispatchEvent(new Event('change', {bubbles: true}));
        });
        Array.prototype.forEach.call(el.querySelectorAll('select'), function (sel) {
          if (sel.getAttribute('data-ly-role') === 'mode') return;
          sel.selectedIndex = 0;
          if (sel.multiple) {
            Array.prototype.forEach.call(sel.options, function (opt) { opt.selected = false; });
          }
          sel.dispatchEvent(new Event('change', {bubbles: true}));
        });
        Array.prototype.forEach.call(el.querySelectorAll('input[type="checkbox"]'), function (cb) {
          if (cb.checked) {
            cb.checked = false;
            cb.dispatchEvent(new Event('change', {bubbles: true}));
          }
        });
        if (bridge) bridge.actionRequested(uid, 'slicer-clear');
      }, 'clear'));
    } else if (el.classList.contains('title-card')) {
      /* No bar at all. Every button here is an operation ON a chart or a KPI --
         edit its notes, restyle it, reorder it, delete it -- and the heading has
         none of those. Showing the chart toolbar on it would offer to "remove
         the chart" on the dashboard's title, which the page would then have to
         refuse; the card body and its edges are the whole of its affordance. */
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

    el.tabIndex = 0;
    el.addEventListener('pointerdown', function () { select(el); });

    /* Free canvas only: the card body itself is a drag handle, the way a window
     * manager behaves. Grid mode is left alone -- there the plot fills the card
     * and stealing every pointerdown would break Plotly's own pan/zoom.
     *
     * Guarded against interactive descendants, and deliberately NOT the plot:
     * the plot is skipped too, because dragging a chart is a real gesture in
     * its own right and taking it away would be a regression. The grip, the
     * grip and the action bar keep their own handlers. */
    if (FREE) {
      el.addEventListener('pointerdown', function (ev) {
        if (ev.button !== 0) return;
        var t = ev.target;
        if (t.closest && t.closest('.ly-grip, .ly-bar, .ly-sel, ' +
                                    'button, input, select, textarea, label, ' +
                                    '[contenteditable], ' +
                                    '.notes, .slicer-body')) return;
        var rect = el.getBoundingClientRect(), pad = 9;
        var west = ev.clientX - rect.left <= pad;
        var east = rect.right - ev.clientX <= pad;
        var north = ev.clientY - rect.top <= pad;
        var south = rect.bottom - ev.clientY <= pad;
        var edge = (north ? 'top' : (south ? 'bottom' : '')) +
                   (west ? 'left' : (east ? 'right' : ''));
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
      card.style.height = Number(geom.h || 120) + 'px';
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

      if (valueNode) {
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
      if (labelNode) labelNode.textContent = String(kpi.label || kpi.name || 'KPI');
      if (valueNode) valueNode.textContent = fullVal;
      var sparkCfg = (kpi.sparkline && typeof kpi.sparkline === 'object') ? kpi.sparkline : null;
      var headNeg = String(kpi.value == null ? '' : kpi.value).trim().indexOf('-') === 0;
      if (deltaNode) {
        var hideDelta = sparkCfg && sparkCfg.show_delta === false;
        var deltaTxt = hideDelta ? '' : (kpi.delta != null ? String(kpi.delta) : (kpi.trend_change_pct == null ? '' : ((kpi.trend_change_pct >= 0 ? '\u25b2 ' : '\u25bc ') + Math.abs(Number(kpi.trend_change_pct)).toFixed(1) + '%')));
        deltaNode.textContent = deltaTxt;
        var isDown = kpi.trend_direction === 'down' || headNeg || (deltaTxt && (deltaTxt.indexOf('\u25bc') === 0 || deltaTxt.indexOf('-') === 0));
        deltaNode.style.color = !deltaTxt ? '' : (isDown ? '#f87171' : '#34d399');
        if (deltaTxt) deltaNode.title = isDown ? 'Negative trend' : 'Positive trend';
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
            var effDown = kpi.trend_direction === 'down' || headNeg || Number(kpi.trend_change_pct) < 0;
            var sCol = (sparkCfg && sparkCfg.color_mode === 'custom' && sparkCfg.line_color) ? sparkCfg.line_color : (effDown ? '#ef4444' : '#22c55e');
            line.setAttribute('points', points); line.setAttribute('fill', 'none');
            line.setAttribute('stroke', sCol);
            line.setAttribute('stroke-width', '2.3'); line.setAttribute('stroke-linecap', 'round');
            sparkNode.appendChild(line); sparkNode.style.display = 'block';
          } else sparkNode.style.display = 'none';
        }
      }
    });
    Array.prototype.forEach.call(host.querySelectorAll('.kpi-card[data-kpi]'),
      function (card) {
        if (!keep[String(card.getAttribute('data-kpi'))]) card.remove();
      });
    syncCanvasHeight(host);
  }
  window.__lytrizeSyncKpis = syncKpis;
  /* Live slicer-card patch path (the counterpart of __lytrizeSyncKpis). This
   * was missing: every caller guarded on window.__lytrizeSyncSlicers, which
   * was undefined, so every slicer add/edit/remove silently no-op'd and the
   * board never showed the card until a full reload. */
  window.__lytrizeSyncSlicers = syncSlicers;

  /* Slicer cards are also content-only board changes. Rebuilding the report
   * for add/edit/remove used to serialize the full data payload and reload all
   * charts. Create the controls in place; the live-filter worker receives the
   * new definitions and supplies list options without blocking this document.
   * Python keeps the full regeneration fallback for widget families that are
   * not represented by the live select controls yet. */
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

    function controlFor(slicer, spec, selected, key) {
      var widget = String(slicer.widget || 'list').toLowerCase();
      var uidStr = String(slicer.uid || ('slicer-' + key));
      var body = document.createElement('div');
      body.className = 'slicer-controls';
      if (widget === 'list') {
        var list = document.createElement('div');
        list.className = 'slicer-list';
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
        if (dateRange) {
          loMin = (spec.min_ms != null) ? spec.min_ms : Date.parse(String(spec.min || '').replace(' ', 'T'));
          loMax = (spec.max_ms != null) ? spec.max_ms : Date.parse(String(spec.max || '').replace(' ', 'T'));
          loStep = (spec.step_ms != null) ? spec.step_ms : 86400000;
          hiStep = loStep;
          var loMs = spec.low_ms != null ? spec.low_ms : Date.parse(String(spec.low || '').replace(' ', 'T'));
          var hiMs = spec.high_ms != null ? spec.high_ms : Date.parse(String(spec.high || '').replace(' ', 'T'));
          loVal = (loMs === loMs) ? loMs : loMin;   /* NaN check */
          hiVal = (hiMs === hiMs) ? hiMs : loMax;
        }
        if (loMin == null) loMin = 0;
        if (loMax == null) loMax = 100;
        if (loStep == null) loStep = 1;
        var lo = document.createElement('input');
        lo.className = 'slicer-select';
        lo.type = 'range'; lo.min = String(loMin); lo.max = String(loMax); lo.step = Number(loStep);
        lo.setAttribute('data-ly-role', 'low'); lo.dataset.lySlicer = key; lo.dataset.lyUid = uidStr;
        if (dateRange) lo.dataset.lyEpoch = '1';
        if (loVal != null && loVal !== '') lo.value = String(loVal);
        var hi = document.createElement('input');
        hi.className = 'slicer-select';
        hi.type = 'range'; hi.min = String(loMin); hi.max = String(loMax); hi.step = Number(hiStep);
        hi.setAttribute('data-ly-role', 'high'); hi.dataset.lySlicer = key; hi.dataset.lyUid = uidStr;
        if (dateRange) hi.dataset.lyEpoch = '1';
        if (hiVal != null && hiVal !== '') hi.value = String(hiVal);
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
        var dates = document.createElement('div');
        dates.className = 'ly-range-dates';
        dates.setAttribute('data-ly-range-dates', uidStr);
        function lySync() {
          loL.textContent = lyFmt(lo);
          hiL.textContent = lyFmt(hi);
          dates.textContent = lyFmt(lo) + ' \u2192 ' + lyFmt(hi);
        }
        var rangeBox = document.createElement('div');
        rangeBox.className = 'ly-range';
        rangeBox.setAttribute('data-ly-range', uidStr);
        rangeBox.appendChild(lo); rangeBox.appendChild(hi);
        function lyClamp(which) {
          /* The handles are independent inputs, so dragging one past the other
           * produced an inverted window that every downstream comparison then
           * rejected -- silently selecting nothing. */
          if (Number(lo.value) > Number(hi.value)) {
            if (which === 'lo') lo.value = hi.value; else hi.value = lo.value;
          }
        }
        lo.addEventListener('input', function () { lyClamp('lo'); lySync(); });
        hi.addEventListener('input', function () { lyClamp('hi'); lySync(); });
        lySync();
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
      if (!card) {
        card = document.createElement('section');
        card.className = 'tile slicer-card';
        card.setAttribute('data-slicer', key);
        var content = document.createElement('div');
        content.className = 'slicer';
        var title = document.createElement('b');
        title.className = 'slicer-title';
        var body = document.createElement('div');
        body.className = 'slicer-body';
        var spec0 = slicer.spec && typeof slicer.spec === 'object' ? slicer.spec : {};
        var selected0 = Array.isArray(spec0.values) ? spec0.values : [];
        body.appendChild(controlFor(slicer, spec0, selected0, key));
        content.appendChild(title); content.appendChild(body);
        card.appendChild(content); host.appendChild(card);
        decorate(card);
      }
      var spec = slicer.spec && typeof slicer.spec === 'object' ? slicer.spec : {};
      var widgetSignature = JSON.stringify([slicer.widget || 'list', slicer.column || '',
        uid, (spec.options || []).length, spec.min, spec.max, spec.step, spec.bounds_kind,
        spec.values || [], spec.low, spec.high, spec.value, spec.n, spec.mode, spec.least]);
      var focusedInside = document.activeElement && card.contains(document.activeElement);
      if (card.dataset.lyWidgetSignature !== widgetSignature && !focusedInside) {
        var existingBody = card.querySelector('.slicer-body');
        if (existingBody) {
          while (existingBody.firstChild) existingBody.removeChild(existingBody.firstChild);
          existingBody.appendChild(controlFor(slicer, spec,
            Array.isArray(spec.values) ? spec.values : [], key));
        }
        card.dataset.lyWidgetSignature = widgetSignature;
      }
      if (geom.x !== undefined) card.style.left = (Number(geom.x) * 100) + '%';
      if (geom.y !== undefined) card.style.top = Number(geom.y) + 'px';
      if (geom.w !== undefined) card.style.width = (Number(geom.w) * 100) + '%';
      if (geom.h !== undefined) card.style.height = Math.max(SLICER_MIN_H, Number(geom.h)) + 'px';
      else if (!card.style.height) card.style.height = defH + 'px';

      /* GROW TO FIT. A slicer body is not always one short control: a
       * two-handle range slider plus its date echo needs ~90px, and a card
       * pinned at 96px clipped the second handle and the dates -- which looked
       * exactly like "the slider is missing". Measure the real content and
       * take the larger of it and the requested geometry. */
      (function fitSlicerCard() {
        try {
          var need = 0;
          Array.prototype.forEach.call(card.children, function (child) {
            need += child.getBoundingClientRect().height;
          });
          var styled = parseFloat(getComputedStyle(card).paddingTop || 0) +
                       parseFloat(getComputedStyle(card).paddingBottom || 0);
          need += styled + 10;
          var current = card.getBoundingClientRect().height;
          if (need > current) {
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
      var sAccentColor = slicerStyle.accent_color || '';
      var sLabelSize = slicerStyle.label_size;
      var sValueSize = slicerStyle.value_size;
      var sRadius = slicerStyle.border_radius;

      if (sCardBg) { card.style.background = sCardBg; card.setAttribute('data-ly-nostyle', '1'); card.setAttribute('data-ly-nostyle-bg', '1'); }
      else { card.style.background = ''; card.removeAttribute('data-ly-nostyle'); card.removeAttribute('data-ly-nostyle-bg'); }
      if (sBorderColor) { card.style.borderColor = sBorderColor; card.setAttribute('data-ly-nostyle-bd', '1'); }
      else { card.style.borderColor = ''; card.removeAttribute('data-ly-nostyle-bd'); }
      if (sRadius !== undefined && sRadius !== null && sRadius !== '') { card.style.borderRadius = Math.max(0, parseInt(sRadius, 10) || 0) + 'px'; card.setAttribute('data-ly-nostyle-radius', '1'); }
      else { card.style.borderRadius = ''; card.removeAttribute('data-ly-nostyle-radius'); }
      if (sValueColor) { card.style.color = sValueColor; card.setAttribute('data-ly-nostyle-color', '1'); }
      else { card.style.color = ''; card.removeAttribute('data-ly-nostyle-color'); }

      if (titleNode) {
        if (sLabelColor) { titleNode.style.color = sLabelColor; titleNode.setAttribute('data-ly-nostyle-color', '1'); }
        else { titleNode.style.color = ''; titleNode.removeAttribute('data-ly-nostyle-color'); }
        if (sLabelSize !== undefined && sLabelSize !== null && sLabelSize !== '') { titleNode.style.fontSize = Math.max(7, parseInt(sLabelSize, 10) || 13) + 'px'; titleNode.setAttribute('data-ly-nostyle-size', '1'); }
        else { titleNode.style.fontSize = ''; titleNode.removeAttribute('data-ly-nostyle-size'); }
        titleNode.textContent = String(slicer.label || slicer.column || 'Filter');
      }
      if (bodyNode) {
        bodyNode.style.color = sValueColor || '';
        if (sValueSize !== undefined && sValueSize !== null && sValueSize !== '') { bodyNode.style.fontSize = Math.max(7, parseInt(sValueSize, 10) || 13) + 'px'; bodyNode.setAttribute('data-ly-nostyle-size', '1'); }
        else { bodyNode.style.fontSize = ''; bodyNode.removeAttribute('data-ly-nostyle-size'); }
        if (sAccentColor) { bodyNode.style.accentColor = sAccentColor; bodyNode.setAttribute('data-ly-nostyle-accent', '1'); }
        else { bodyNode.style.accentColor = ''; bodyNode.removeAttribute('data-ly-nostyle-accent'); }
      }
      Array.prototype.forEach.call(card.querySelectorAll('.slicer-select, .slicer-search'), function (ctrl) {
        if (sValueColor) { ctrl.style.color = sValueColor; ctrl.setAttribute('data-ly-nostyle-color', '1'); }
        else { ctrl.style.color = ''; ctrl.removeAttribute('data-ly-nostyle-color'); }
        if (sValueSize !== undefined && sValueSize !== null && sValueSize !== '') { ctrl.style.fontSize = Math.max(7, parseInt(sValueSize, 10) || 13) + 'px'; ctrl.setAttribute('data-ly-nostyle-size', '1'); }
        else { ctrl.style.fontSize = ''; ctrl.removeAttribute('data-ly-nostyle-size'); }
        if (sAccentColor) { ctrl.style.accentColor = sAccentColor; ctrl.setAttribute('data-ly-nostyle-accent', '1'); }
        else { ctrl.style.accentColor = ''; ctrl.removeAttribute('data-ly-nostyle-accent'); }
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
                ctrl.type === 'range' || ctrl.type === 'number')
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
            bridge.slicerChanged(String(idx), JSON.stringify(payload));
          } catch (e) {}
        }
        /* A search box fires per keystroke: debouncing keeps one regen per
         * word rather than one per letter. Every other control reports
         * immediately -- change events are already discrete. */
        if (ctrl.type === 'text' || ctrl.type === 'search' || ctrl.type === undefined) {
          if (timer) clearTimeout(timer);
          timer = setTimeout(send, 350);
        } else {
          send();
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

  /* Exposed for the in-app injector: a chart generated while the board is
   * on screen is inserted as a finished card, and only then needs the edit
   * chrome (selection ring, grip, bar) and the note wiring. Keeps
   * decorate() single-sourced -- the same code paths the initial document
   * uses. */
  window.__lytrizeDecorateCard = function (el) { if (el) decorate(el); };
  window.__lytrizeWireNotes = wireNotes;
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
.ly-range { display: flex; flex-direction: column; gap: 2px; }
.ly-range input[type="range"] { width: 100%; margin: 0; }
.ly-range-dates { font-size: 11px; opacity: 0.78; margin-top: 2px;
  font-variant-numeric: tabular-nums; white-space: nowrap; }
"""


def editor_css(accent: str = "#6163df") -> str:
    """The overlay CSS, with the accent substituted in.

    The accent comes from the theme rather than being hard-coded, so the grips
    and selection outline belong to the report the user actually chose.
    """
    safe = str(accent or "#6163df").strip() or "#6163df"
    css = EDITOR_CSS.replace("__ACCENT__", safe) + _EDITOR_RANGE_CSS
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
        "        if(window.__lytrizeRegisterModel) window.__lytrizeRegisterModel(f.key, f.model);\n"
        "        if(window.__lytrizeAddModel) window.__lytrizeAddModel(f.key, f.model);\n"
        "        if(window.__lytrizeDrawChart) window.__lytrizeDrawChart(f.key);\n"
        "      }\n"
        "    });\n"
        "    added.forEach(function(card){\n"
        "      if(window.__lytrizeDecorateCard) window.__lytrizeDecorateCard(card);\n"
        "    });\n"
        "    if(window.__lytrizeWireNotes) window.__lytrizeWireNotes();\n"
        "    if(window.__lytrizeSyncHeight) window.__lytrizeSyncHeight();\n"
        "    added.forEach(function(card){\n"
        "      card.classList.add('ly-working');\n"
        "      setTimeout(function(){ card.classList.remove('ly-working'); }, 1500);\n"
        "    });\n"
        "    /* Re-apply the active slicer selection over the new model. */\n"
        "    if(window.__lytrizeDrawAll) window.__lytrizeDrawAll();\n"
        "    return fragments.length;\n"
        "  } catch (error) {\n"
        "    added.forEach(function(card){ if(card.parentNode) card.parentNode.removeChild(card); });\n"
        "    try { if(window.bridge && window.bridge.actionRequested)\n"
        "      window.bridge.actionRequested('__injection__', 'failed'); } catch (e) {}\n"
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
        "        var oldCh=existing.querySelector('.chart[id^=\"chart-\"], .table-wrap[id^=\"table-\"]');\n"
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
        "      updatedCards.push(nextCard);\n"
        "      if(f.model){\n"
        "        if(window.__lytrizeRegisterModel) window.__lytrizeRegisterModel(f.key, f.model);\n"
        "        if(window.__lytrizeAddModel) window.__lytrizeAddModel(f.key, f.model);\n"
        "        if(window.__lytrizeDrawChart) window.__lytrizeDrawChart(f.key);\n"
        "      }\n"
        "    });\n"
        "    if(oldKeys.length && window.__lytrizeRemoveWorkerModels){\n"
        "      window.__lytrizeRemoveWorkerModels(oldKeys);\n"
        "    }\n"
        "    updatedCards.forEach(function(card){\n"
        "      if(window.__lytrizeDecorateCard) window.__lytrizeDecorateCard(card);\n"
        "    });\n"
        "    if(window.__lytrizeWireNotes) window.__lytrizeWireNotes();\n"
        "    if(window.__lytrizeSyncHeight) window.__lytrizeSyncHeight();\n"
        "    if(window.__lytrizeDrawAll) window.__lytrizeDrawAll();\n"
        "    return updatedCards.length;\n"
        "  } catch(error) {\n"
        "    try { if(window.bridge && window.bridge.actionRequested)\n"
        "      window.bridge.actionRequested('__injection__', 'failed'); } catch (e) {}\n"
        "    return -1;\n"
        "  }\n"
        "})(" + payload + ");"
    )

