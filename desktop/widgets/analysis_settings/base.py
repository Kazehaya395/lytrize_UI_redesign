"""Shared flat-section helpers + 3-tab builder contract (no cards)."""
from __future__ import annotations
import math
import logging
from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPixmap, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (QApplication, QColorDialog, QCheckBox, QComboBox, QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QLineEdit, QPushButton, QSizePolicy, QSlider, QSpinBox, QStyle, QStyledItemDelegate, QStyleOptionButton, QStyleOptionViewItem, QVBoxLayout, QWidget)
from desktop.theme import group_label_style, label_style, resolve_color, input_style, PAGE_MARGINS

log = logging.getLogger(__name__)

def _fallback(mode):
    """Perform fallback."""
    return None
CTA_TEXT = '\u25b6 Generate Charts'
CTA_TEXT_EDIT = '\U0001f4be Update Chart'
COMPACT_W = 240
PAGE_SPACING = 10
ROW_SPACING = 6
HINT_GAP = 4
SECTION_GAP = 14
# Lines reserved for a section's description row. Sections in the same row
# share this height so their controls line up whatever the text says (and a
# section with no description still reserves the slot instead of jumping up).
HINT_ROW_LINES = 2
PILL_W = 128
# Compact Generate field width -- the annotated design's 210px field. Shared
# by every builder (base owns it so ``FLOW_MIN_COL`` cannot drift from it).
GEN_W = 210
# Minimum width one Generate section box needs before the next section wraps
# onto the following line: the compact field (``GEN_W``) plus the section's
# own 12px side margins. See ``FlowGrid``.
FLOW_MIN_COL = GEN_W + 24
# Generous default pane width for a page that has not been shown yet, so a
# headless build still gets a sane line-break instead of one item per line.
FLOW_ASSUMED_W = 1440
_CHECKED_ROLE = Qt.UserRole + 1
_CHECK_BOX = True
CHECK_ROW_H = 28
MAX_VISIBLE_ROWS = 8
POPUP_MIN_W = 260
def section_label(text):
    """Perform section label."""
    lbl = QLabel(text)
    lbl.setStyleSheet(group_label_style())
    lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    lbl.setProperty('theme_role', 'section')
    return lbl
def hint_label(text):
    """Perform hint label."""
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setStyleSheet(label_style())
    lbl.setProperty('theme_role', 'label')
    return lbl
def cap_widget(w, width=COMPACT_W):
    """Perform cap widget."""
    w.setFixedWidth(width)
    w.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    w.setProperty('capped', True)
    return w
def _row_pen(option):
    """Perform row pen."""
    try:
        return option.widget.palette().color(QPalette.Text)
    except Exception:
        try:
            return QApplication.palette().color(QPalette.Text)
        except Exception:
            return QColor('#e2e8f0')
class _CheckDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        """Paint the widget."""
        painter.save()
        try:
            checked = bool(index.data(_CHECKED_ROLE))
            hover = bool(option.state & QStyle.State_MouseOver)
            sel = bool(option.state & QStyle.State_Selected)
            pal = option.palette if hasattr(option, 'palette') else QApplication.palette()
            bg = pal.color(QPalette.Highlight) if (hover or sel) else pal.color(QPalette.Base)
            painter.fillRect(option.rect, bg)
            r = option.rect.adjusted(8, 0, -8, 0)
            box = QStyleOptionButton()
            box.rect = QRect(r.left(), r.center().y() - 8, 16, 16)
            box.state = QStyle.State_Enabled | (QStyle.State_On if checked else QStyle.State_Off)
            QApplication.style().drawControl(QStyle.CE_CheckBox, box, painter)
            painter.setPen(_row_pen(option))
            text = index.data(Qt.DisplayRole) or ''
            painter.drawText(r.adjusted(26, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, str(text))
        finally:
            painter.restore()
    def sizeHint(self, option, index):
        """Return the preferred widget size."""
        return QSize(200, CHECK_ROW_H)
class _MultiSelectPopup(QWidget):
    selection_changed = Signal(list)
    def __init__(self, items=None, parent=None):
        """Initialize the instance and its state."""
        super().__init__(parent, Qt.Popup)
        self.setObjectName('multi_select_popup')
        self._items = list(items or [])
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(2)
        self.list = QListWidget()
        self.list.setObjectName('multi_select_list')
        try:
            self.list.setItemDelegate(_CheckDelegate())
        except Exception:
            pass
        for it in self._items:
            li = QListWidgetItem(str(it))
            li.setData(_CHECKED_ROLE, False)
            self.list.addItem(li)
        self.list.itemPressed.connect(self._on_row_pressed)
        lay.addWidget(self.list)
        foot = QHBoxLayout()
        self.lbl_count = QLabel('')
        self.lbl_count.setProperty('theme_role', 'label')
        try:
            self.lbl_count.setStyleSheet(label_style())
        except Exception:
            pass
        foot.addWidget(self.lbl_count)
        foot.addStretch()
        bclear = QPushButton('Clear')
        bclear.setProperty('kind', 'ghost')
        bclear.clicked.connect(self._clear)
        foot.addWidget(bclear)
        bdone = QPushButton('Done')
        bdone.setProperty('kind', 'ghost')
        bdone.clicked.connect(self.hide)
        foot.addWidget(bdone)
        lay.addLayout(foot)
        self._sync_footer()
    def current_selected(self):
        """Perform current selected."""
        out = []
        for i in range(self.list.count()):
            li = self.list.item(i)
            if li.data(_CHECKED_ROLE):
                out.append(li.text())
        return out
    def set_checked(self, values):
        """Set checked."""
        want = set(values or [])
        for i in range(self.list.count()):
            li = self.list.item(i)
            li.setData(_CHECKED_ROLE, li.text() in want)
        self._sync_footer()
    def _on_row_pressed(self, item):
        """Handle the row pressed event."""
        try:
            item.setData(_CHECKED_ROLE, not bool(item.data(_CHECKED_ROLE)))
        except Exception:
            pass
        self._sync_footer()
        self.selection_changed.emit(self.current_selected())
    def _clear(self):
        """Clear the widget."""
        self.set_checked([])
        self.selection_changed.emit([])
    def _sync_footer(self):
        """Synchronize footer."""
        try:
            self.lbl_count.setText(f'{len(self.current_selected())} selected')
        except Exception:
            pass
    def show_below(self, anchor):
        """Display below."""
        try:
            pt = anchor.mapToGlobal(QPoint(0, anchor.height()))
            self.setMinimumWidth(max(POPUP_MIN_W, anchor.width()))
            self.move(pt)
        except Exception:
            pass
        self.show()
class MultiSelectCombo(QComboBox):
    selection_changed = Signal(list)
    PLACEHOLDER = 'Select…'
    def __init__(self, items=None, parent=None, placeholder=None):
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._items = list(items or [])
        self._popup = None
        self._placeholder = self.PLACEHOLDER if placeholder is None else str(placeholder)
        self.setEditable(False)
        try:
            self.setInsertPolicy(QComboBox.NoInsert)
            if hasattr(self, 'setPlaceholderText'):
                self.setPlaceholderText(self._placeholder)
        except Exception:
            pass
        self._update_text()
    def showPopup(self):
        """Display popup."""
        try:
            if self._popup is None:
                self._popup = _MultiSelectPopup(self._items, self)
                self._popup.selection_changed.connect(self._on_popup_changed)
            else:
                cur = set(self.current_selected())
                self._popup.set_checked(sorted(cur))
            self._popup.show_below(self)
        except Exception:
            super().showPopup()
    def hidePopup(self):
        """Hide popup."""
        try:
            super().hidePopup()
        except Exception:
            pass
    def keyPressEvent(self, e):
        """Handle keyboard shortcuts and key presses."""
        super().keyPressEvent(e)
    def current_selected(self):
        """Perform current selected."""
        if self._popup is not None:
            try:
                return self._popup.current_selected()
            except Exception:
                pass
        return list(getattr(self, '_sel', []))
    def set_selection(self, values):
        """Set selection."""
        self._sel = list(values or [])
        if self._popup is not None:
            try:
                self._popup.set_checked(self._sel)
            except Exception:
                pass
        self._update_text()
    def set_item_checked(self, name, checked):
        """Set item checked."""
        cur = self.current_selected()
        if checked and name not in cur:
            cur.append(name)
        elif (not checked) and name in cur:
            cur = [c for c in cur if c != name]
        self.set_selection(cur)
    def clear_all(self):
        """Clear all."""
        self.set_selection([])
    def _after_change(self):
        """Perform after change."""
        self._update_text()
        try:
            self.selection_changed.emit(self.current_selected())
        except Exception:
            pass
    def _on_popup_changed(self, sel):
        """Handle the popup changed event."""
        self._sel = list(sel)
        self._update_text()
        try:
            self.selection_changed.emit(list(sel))
        except Exception:
            pass
    def _update_text(self):
        """Update text."""
        sel = list(getattr(self, '_sel', []))
        try:
            self.clear()
            if not sel:
                ph = getattr(self, '_placeholder', self.PLACEHOLDER)
                if hasattr(self, 'setPlaceholderText') and ph:
                    self.setPlaceholderText(ph)
                    self.setCurrentIndex(-1)
                else:
                    self.addItem(ph)
            elif len(sel) <= 3:
                self.addItem(', '.join(sel))
            else:
                self.addItem(f'{len(sel)} selected')
        except Exception:
            pass
def multi_select_combo(items, placeholder=None):
    """Perform multi select combo."""
    return MultiSelectCombo(list(items or []), placeholder=placeholder)
def page_root():
    """Perform page root."""
    root = QWidget()
    rl = QVBoxLayout(root)
    rl.setContentsMargins(*PAGE_MARGINS)
    rl.setSpacing(PAGE_SPACING)
    return root, rl
def section_box(title, body, hint=''):
    """A titled section: header, description, then the control.

    The description row is a FIXED-height slot whether or not there is
    anything to put in it. Without that reservation each section sized its
    header block to its own text, so in a row of siblings a two-line hint
    pushed its control further down than a one-line (or absent) hint and the
    controls ended up on a staircase instead of one line. The rule is that
    the control sits at the same height in every section of the row, no
    matter what the wording or line count is.
    """
    wrap = QWidget()
    wl = QVBoxLayout(wrap)
    wl.setContentsMargins(12, 4, 12, 4)
    wl.setSpacing(HINT_GAP)
    wl.addWidget(section_label(title))
    hint_text = str(hint or '').strip()
    hint_w = hint_label(hint_text)
    try:
        hint_w.setFixedHeight(hint_w.fontMetrics().height() * HINT_ROW_LINES)
    except Exception:
        pass
    hint_w.setVisible(bool(hint_text))
    wrap._hint_label = hint_w
    wrap._has_hint = bool(hint_text)
    wl.addWidget(hint_w)
    wl.addWidget(body)
    return wrap
class FlowGrid(QWidget):
    """Generate sections packed across the pane, wrapping onto new lines.

    The old panels were Streamlit ones and a ``st.columns(n)`` column always
    spanned its share of the page, so the controls sat side by side across the
    viewport. A fixed "three sections per row" grid instead stopped a third of
    the way across and left the whole right-hand side of the tab empty -- the
    reported "why is this leaving empty space, fill the viewport" -- while
    also making the page taller than the pane it sits in.

    This is the fix. A line holds as many sections as fit at ``min_col``
    width; the sections on that line stretch to equal shares of the pane, so
    the line is filled edge to edge and every line has the SAME column count,
    which is what keeps the wrapped remainder aligned under the columns above
    it. What does not fit wraps onto the next line and stays at the left.
    The pane then only ever needs its vertical scrollbar for the wrapped
    lines, never for a grid that was wider than the space it was given.

    Re-flows on every resize: a narrow pane drops to fewer columns per line
    instead of clipping, a wide one to more (the eight categorical controls
    fit on one line once the pane is wide enough for them).
    """

    def __init__(self, min_col=FLOW_MIN_COL, gap=SECTION_GAP, parent=None):
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._min_col = int(min_col)
        self._gap = int(gap)
        self._items = []
        self._hidden = set()
        self._rows = 0
        self._cols = 0
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(self._gap)
        grid.setVerticalSpacing(PAGE_SPACING)
        self._grid = grid
        try:
            self.setMinimumWidth(self._min_col)
        except Exception:
            pass

    @staticmethod
    def _is_alive(widget):
        """Return whether alive."""
        try:
            import shiboken6
            return bool(shiboken6.isValid(widget))
        except Exception:
            try:
                widget.isVisible()
                return True
            except RuntimeError:
                return False

    # -- Content -----------------------------------------------------------
    def add_section(self, widget):
        """Add one section box, in slot order, and re-flow the grid."""
        try:
            widget.setParent(self)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        except Exception:
            pass
        self._items.append(widget)
        self._relayout(force=True)
        return widget

    def set_section_hidden(self, widget, hidden, relayout=True):
        """Show or hide one section box and re-flow the survivors."""
        if not self._is_alive(widget):
            return
        was = widget in self._hidden
        now = bool(hidden)
        if was == now:
            return
        if now:
            self._hidden.add(widget)
            widget.hide()
        else:
            self._hidden.discard(widget)
        if relayout:
            self._relayout(force=True)

    def relayout(self):
        """Force a single synchronous re-flow after batched visibility changes."""
        self._relayout(force=True)

    def visible_sections(self):
        """The live boxes currently shown, in slot order."""
        return tuple(w for w in self._items if w not in self._hidden and self._is_alive(w))

    def columns(self):
        """Columns per line at the last re-flow (0 before the first one)."""
        return self._cols

    def sections(self):
        """The section boxes, in slot order (what ``add_section`` took)."""
        return tuple(w for w in self._items if self._is_alive(w))

    def line_count(self):
        """Perform line count."""
        return self._rows

    # -- Layout ------------------------------------------------------------
    def _col_count(self):
        """Perform col count."""
        n = len(self.visible_sections())
        if n <= 0:
            return 1
        avail = self.width() if self.isVisible() else 0
        if avail <= 0:
            avail = FLOW_ASSUMED_W
        fit = int((avail + self._gap) // (self._min_col + self._gap))
        return max(1, min(int(fit), n))

    def resizeEvent(self, event):
        """Handle widget resize adjustments."""
        super().resizeEvent(event)
        self._relayout()

    def showEvent(self, event):
        """Handle widget show initialization."""
        super().showEvent(event)
        self._relayout(force=True)

    def _relayout(self, force=False):
        """Recompute layout for the widget."""
        items = self.visible_sections()
        n = len(items)
        cols = self._col_count() if n > 0 else 0
        rows = ((n + cols - 1) // cols) if n > 0 else 0
        if not force and cols == self._cols and rows == self._rows:
            return
        self._cols = cols
        self._rows = rows

        # Sections stay owned directly by FlowGrid (self) -- taking layout
        # items never reparents or deletes child widgets, and hidden widgets
        # stay hidden cleanly instead of overlapping at (0, 0).
        while self._grid.count():
            self._grid.takeAt(0)
        for w in self._items:
            if w in self._hidden and self._is_alive(w):
                w.hide()

        prev_cols = self._grid.columnCount()
        for c in range(max(prev_cols, cols)):
            self._grid.setColumnStretch(c, 1 if c < cols else 0)

        row_buckets = {}
        for idx, w in enumerate(items):
            r = idx // cols
            c = idx % cols
            w.show()
            self._grid.addWidget(w, r, c)
            row_buckets.setdefault(r, []).append(w)
        # Collapse hint slots on rows where every sibling has an empty hint;
        # keep uniform hint height on rows where any sibling has a hint.
        for row_widgets in row_buckets.values():
            any_hint = any(bool(getattr(w, '_has_hint', False)) for w in row_widgets)
            for w in row_widgets:
                hl = getattr(w, '_hint_label', None)
                if hl is not None:
                    try:
                        hl.setVisible(any_hint)
                    except Exception:
                        pass


def grid_row(label, widget, label_w=120, row_key=None):
    """Perform grid row."""
    row = QWidget()
    row.setProperty('grid_row', True)
    if row_key:
        row.setProperty('row_key', str(row_key))
    hl = QHBoxLayout(row)
    hl.setContentsMargins(0, 0, 0, 0)
    hl.setSpacing(ROW_SPACING)
    lab = section_label(label)
    lab.setFixedWidth(label_w)
    hl.addWidget(lab)
    hl.addWidget(widget)
    hl.addStretch()
    return row

# --- Legend / colour-bar placement controls ---------------------------------
# The choice lists live in the backend (``chart_display``) so the UI can never
# drift from what the renderer actually understands. They are read through a
# guarded import: the settings panels are importable on their own (tests, the
# headless builder), and a missing backend must degrade to a still-usable UI
# rather than an ImportError at module load.
def _chart_option_list(name, fallback):
    """Perform chart option list."""
    try:
        from chart_display import LEGEND_POSITIONS, LEGEND_ORIENTATIONS, LEGEND_ORDERS, COLORBAR_POSITIONS
        return {'legend_position': LEGEND_POSITIONS,
                'legend_orientation': LEGEND_ORIENTATIONS,
                'legend_order': LEGEND_ORDERS,
                'colorbar_position': COLORBAR_POSITIONS}[name]
    except Exception:
        return list(fallback)


def legend_position_row(layout_opts, on_change, label='Legend position',
                        width=COMPACT_W):
    """A legend-position combo holding all eight placements.

    Returns ``(row, combo)``. The combo keeps the historical attribute name
    ``_cb_legpos`` on the caller when it is assigned there, so every builder's
    existing prefill keeps working.
    """
    combo = QComboBox()
    items = _chart_option_list('legend_position',
                               ['Top Right', 'Top Left', 'Top Center',
                                'Bottom Right', 'Bottom Left', 'Bottom Center',
                                'Left', 'Right'])
    combo.addItems(items)
    want = str(layout_opts.get('legend_position', 'Top Right') or 'Top Right')
    if want not in items:
        want = 'Top Right'
    combo.setCurrentText(want)
    combo.setToolTip('Where the legend sits: in a side column, or as a\n'
                     'horizontal band above / below the plot.')
    combo.currentTextChanged.connect(lambda t: on_change(legend_position=t))
    cap_widget(combo, width)
    return grid_row(label, combo, row_key='legend_position'), combo


def legend_orientation_row(layout_opts, on_change, label='Legend layout',
                           width=COMPACT_W):
    """Auto / Vertical / Horizontal, the series order, and the click action.

    ``Auto`` lets the renderer choose: a side dock draws a vertical stack, a
    Top/Bottom band (or any position too wide for a column on a narrow card)
    draws a horizontal row. They are separate controls because they answer
    different questions -- which way the items run, in what order, and what a
    click on a legend entry does.
    """
    wrap = QWidget()
    lay = QHBoxLayout(wrap)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(ROW_SPACING)
    orient = QComboBox()
    oitems = _chart_option_list('legend_orientation',
                                ['Auto', 'Vertical', 'Horizontal'])
    orient.addItems(oitems)
    owant = str(layout_opts.get('legend_orientation', 'Auto') or 'Auto')
    orient.setCurrentText(owant if owant in oitems else 'Auto')
    orient.setToolTip('Direction the legend items run in. Auto follows the\n'
                      'position: side docks stack, top/bottom run across.')
    pair_w = min(int(width), 108)
    cap_widget(orient, pair_w)
    order = QComboBox()
    oitems2 = _chart_option_list('legend_order', ['Normal', 'Reversed'])
    order.addItems(oitems2)
    want2 = str(layout_opts.get('legend_order', 'Normal') or 'Normal')
    order.setCurrentText(want2 if want2 in oitems2 else 'Normal')
    order.setToolTip('Order the series appear in the legend.\n'
                     'Reversed puts the first series last.')
    cap_widget(order, pair_w)
    lay.addWidget(orient)
    lay.addWidget(order)
    lay.addStretch()
    orient.currentTextChanged.connect(
        lambda t: on_change(legend_orientation=t))
    order.currentTextChanged.connect(lambda t: on_change(legend_order=t))
    wrap._orient = orient
    wrap._order = order
    row = grid_row(label, wrap, row_key='legend_layout')

    # The click action gets its OWN row: three combos plus a label do not fit a
    # 240px control column, and squeezing them in is what produced the cramped,
    # overlapping rows this pane was reported for.
    click_wrap = QWidget()
    click_lay = QHBoxLayout(click_wrap)
    click_lay.setContentsMargins(0, 0, 0, 0)
    click_lay.setSpacing(ROW_SPACING)
    click = QComboBox()
    citems = ['Toggle item', 'Toggle others', 'Do nothing']
    click.addItems(citems)
    ckeys = ['toggle', 'toggleothers', 'false']
    cwant = str(layout_opts.get('legend_itemclick', 'toggle') or 'toggle')
    click.setCurrentText(citems[ckeys.index(cwant)] if cwant in ckeys else citems[0])
    click.setToolTip('What clicking a legend entry does in the chart.\n'
                     '"Toggle others" hides every other series at once.')
    cap_widget(click, width)
    click_lay.addWidget(click)
    click_lay.addStretch()
    click.currentTextChanged.connect(
        lambda t: on_change(legend_itemclick=ckeys[citems.index(t)]))
    click_wrap._click = click
    click_row = grid_row('Click', click_wrap, row_key='legend_click')
    return row, orient, order, click, click_row


_CB_ORIENTS = ('Auto', 'Vertical', 'Horizontal')


def colorbar_position_row(layout_opts, on_change, label='Colorbar position',
                          width=COMPACT_W):
    """Colour-bar placement (Right / Left / Top / Bottom) + its orientation.

    A Top/Bottom bar is drawn horizontally under or over the plot; a Left/Right
    bar is a vertical strip. ``Auto`` orientation follows the position, so the
    second control is only needed to override that (e.g. a right-hand bar laid
    out horizontally is a valid, if unusual, choice).
    """
    wrap = QWidget()
    lay = QHBoxLayout(wrap)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(ROW_SPACING)
    pos = QComboBox()
    items = _chart_option_list('colorbar_position',
                               ['Right', 'Left', 'Top', 'Bottom'])
    pos.addItems(items)
    want = str(layout_opts.get('colorbar_position', 'Right') or 'Right')
    pos.setCurrentText(want if want in items else 'Right')
    pos.setToolTip('Where the colour range sits: as a side strip, or as a\n'
                   'horizontal bar above / below the plot.')
    pair_w = min(int(width), 108)
    cap_widget(pos, pair_w)
    orient = QComboBox()
    orient.addItems(['Auto', 'Vertical', 'Horizontal'])
    owant = str(layout_opts.get('colorbar_orientation', 'Auto') or 'Auto')
    orient.setCurrentText(owant if owant in _CB_ORIENTS else 'Auto')
    orient.setToolTip('Auto follows the position (Top/Bottom draw across).')
    cap_widget(orient, pair_w)
    lay.addWidget(pos)
    lay.addWidget(orient)
    lay.addStretch()
    pos.currentTextChanged.connect(
        lambda t: on_change(discrete=True, colorbar_position=t))
    orient.currentTextChanged.connect(
        lambda t: on_change(discrete=True, colorbar_orientation=t))
    wrap._pos = pos
    wrap._orient = orient
    return grid_row(label, wrap, row_key='colorbar_position'), pos, orient

def exp_slider_with_readout(maximum, value, k=2.0, readout_width=60, decimals=2):
    """A non-linear slider whose response is an exponential approach curve.

    The linear 0..max slider left more than half its travel below the point
    where the chart visibly reacts ("bar gap" report, 2026-11-24). The wire is
    ``value = maximum * (1 - exp(-k * t)) / (1 - exp(-k))`` for slider fraction
    ``t`` in [0, 1]: equal travel buys more change near zero and less near the
    far end, so the whole slider does something useful. The spin box still
    reads and writes the REAL value, linearly, so typing 0.35 gives exactly
    0.35 -- only the drag mapping is warped.
    """
    maximum = float(maximum)
    k = float(k) or 2.0
    norm = 1.0 - math.exp(-k)

    def pos_to_value(pos):  # pos: 0..100 -> value in [0, maximum]
        t = max(0.0, min(1.0, float(pos) / 100.0))
        return maximum * (1.0 - math.exp(-k * t)) / norm

    def value_to_pos(val):  # value -> 0..100 slider position
        v = max(0.0, min(maximum, float(val)))
        if maximum <= 0:
            return 0
        return int(round(100.0 * (-math.log(max(1e-9, 1.0 - v / maximum * norm))) / k))

    wrap = QWidget()
    hl = QHBoxLayout(wrap)
    hl.setContentsMargins(0, 0, 0, 0)
    hl.setSpacing(6)
    sl = QSlider(Qt.Horizontal)
    sl.setRange(0, 100)
    sl.setValue(value_to_pos(value))
    sl.setSingleStep(1)
    hl.addWidget(sl, stretch=1)
    spin = QDoubleSpinBox()
    spin.setRange(0.0, maximum)
    spin.setDecimals(decimals)
    spin.setSingleStep(0.01)
    spin.setValue(float(value))
    spin.setFixedWidth(readout_width)
    hl.addWidget(spin)
    def _sync_slider(val):
        sl.blockSignals(True)
        try:
            sl.setValue(value_to_pos(val))
        finally:
            sl.blockSignals(False)

    sl.valueChanged.connect(lambda p: spin.setValue(pos_to_value(p)))
    spin.valueChanged.connect(lambda v: _sync_slider(v))
    spin._sync_slider = _sync_slider
    wrap._as_slider = sl
    wrap._as_spin = spin
    return wrap


def slider_with_readout(minimum, maximum, value, is_int=True, step=1, readout_width=60):
    """Perform slider with readout."""
    wrap = QWidget()
    hl = QHBoxLayout(wrap)
    hl.setContentsMargins(0, 0, 0, 0)
    hl.setSpacing(6)
    sl = QSlider(Qt.Horizontal)
    if is_int:
        sl.setRange(int(minimum), int(maximum))
        sl.setValue(int(value))
        sl.setSingleStep(int(step))
    else:
        sl.setRange(int(minimum * 100), int(maximum * 100))
        sl.setValue(int(float(value) * 100))
        sl.setSingleStep(max(1, int(float(step) * 100)))
    hl.addWidget(sl, stretch=1)
    if is_int:
        spin = QSpinBox()
        spin.setRange(int(minimum), int(maximum))
        spin.setValue(int(value))
    else:
        spin = QDoubleSpinBox()
        spin.setRange(float(minimum), float(maximum))
        spin.setValue(float(value))
        try:
            spin.setSingleStep(float(step))
        except Exception:
            pass
    spin.setFixedWidth(readout_width)
    hl.addWidget(spin)
    def _sync_slider(val):
        sl.blockSignals(True)
        try:
            sl.setValue(int(val) if is_int else int(round(float(val) * 100)))
        finally:
            sl.blockSignals(False)

    if is_int:
        sl.valueChanged.connect(spin.setValue)
        spin.valueChanged.connect(lambda v: _sync_slider(v))
    else:
        sl.valueChanged.connect(lambda v: spin.setValue(v / 100.0))
        try:
            spin.valueChanged.connect(lambda v: _sync_slider(v))
        except Exception:
            pass
    spin._sync_slider = _sync_slider
    wrap._as_slider = sl
    wrap._as_spin = spin
    return wrap
def _chip_style(col):
    """Stylesheet for a colour chip: the row shows the COLOUR itself (as in
    chart_designs.pdf) with the hex value kept on the tooltip."""
    raw = str(col or '').strip().lower()
    if raw in ('', 'auto', 'none'):
        try:
            from desktop.theme import current_mode
            mode = current_mode()
        except Exception:
            mode = "light"
        hexv = '#f8fafc' if mode == 'dark' else '#111827'
    else:
        c = QColor(str(col))
        hexv = c.name() if c.isValid() else '#6163df'
    return ('QPushButton { background: ' + hexv + '; border: 1px solid palette(mid);'
            ' border-radius: 4px; color: transparent; }')


def color_swatch(current, on_pick):
    """Perform color swatch."""
    btn = QPushButton()
    btn.setFixedSize(56, 24)
    btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setProperty('theme_role', 'swatch')
    btn._color_value = str(current or 'auto')
    def _retint(col):
        try:
            val = str(col or 'auto').strip()
            btn._color_value = val
            btn.setText(val)
            btn.setToolTip(val)
            btn.setStyleSheet(_chip_style(val))
        except Exception:
            pass
    btn._retint = _retint
    _retint(current)
    try:
        btn.clicked.connect(lambda: _pick())
    except Exception:
        pass
    def _pick():
        try:
            start = str(getattr(btn, '_color_value', None) or btn.text() or current or '#6163df')
            if start.lower() in ('auto', 'none', ''):
                try:
                    from desktop.theme import current_mode
                    start = '#f8fafc' if current_mode() == 'dark' else '#111827'
                except Exception:
                    start = '#111827'
            col = QColorDialog.getColor(QColor(start))
            if col.isValid():
                btn._retint(col.name())
                on_pick(col.name())
        except Exception:
            pass
    btn._pick = _pick
    return btn
def live_preview_label(text='Preview - 123 Inter'):
    """Perform live preview label."""
    lbl = QLabel(text)
    try:
        lbl.setStyleSheet(label_style())
    except Exception:
        pass
    lbl.setProperty('theme_role', 'preview')
    return lbl
def apply_preview_font(lbl, family, style, size=13):
    """Apply preview font."""
    fam = str(family or 'Inter')
    st = str(style or 'Normal')
    s = st.lower()
    is_bold = 'bold' in s
    is_italic = ('italic' in s) or ('oblique' in s)
    is_under = 'underline' in s
    px = max(12, min(20, int(size or 13)))
    f = QFont(fam, px)
    f.setBold(is_bold)
    try:
        f.setItalic(is_italic)
        f.setUnderline(is_under)
    except Exception:
        pass
    lbl.setFont(f)
    try:
        from desktop.theme import current_mode
        ink = '#f8fafc' if current_mode() == 'dark' else '#111827'
    except Exception:
        ink = '#111827'
    fam_q = fam.replace('"', '')
    weight = '700' if is_bold else '400'
    fstyle = 'italic' if is_italic else 'normal'
    decor = 'underline' if is_under else 'none'
    try:
        lbl.setStyleSheet(
            f'color: {ink}; background: transparent; '
            f'font-family: "{fam_q}"; font-size: {px}px; '
            f'font-weight: {weight}; font-style: {fstyle}; '
            f'text-decoration: {decor};'
        )
    except Exception:
        pass
    lbl._preview_font_args = (fam, st, size)
    lbl.setText(f'Preview - 123 {fam}')
class AnalysisSettingsBase(QWidget):
    values_changed = Signal(dict)
    generate_requested = Signal()
    built = Signal()
    def __init__(self, parent=None):
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._num_cols = []
        self._cat_cols = []
        self._dt_cols = []
        self._palette_names = []
        self._all_cols = []
        self._trace_names = []
        self._group_cols = []
        self.NONE = 'None'
        self._dirty = False
        self._pending = {}
        try:
            from chart_display import default_layout_opts, default_typo_opts
            self._layout_opts = default_layout_opts()
            self._typo_opts = default_typo_opts()
        except Exception:
            self._layout_opts = {}
            self._typo_opts = {}
        self._suppress = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
    def set_context(self, num_cols=None, cat_cols=None, dt_cols=None, palette_names=None, all_cols=None, trace_names=None, group_cols=None, dim_cols=None, geo_profile=None):
        """Set context."""
        self._num_cols = list(num_cols or [])
        self._cat_cols = list(cat_cols or [])
        self._dt_cols = list(dt_cols or [])
        self._palette_names = list(palette_names or [])
        self._all_cols = list(all_cols or [])
        self._trace_names = list(trace_names or [])
        self._geo_profile = dict(geo_profile) if isinstance(geo_profile, dict) else None
        if dim_cols is not None:
            # Explicit dimension pool from the page (text + datetime, minus
            # whatever the user classified as a metric).
            self._group_cols = list(dim_cols)
        elif group_cols is not None:
            self._group_cols = list(group_cols)
        else:
            # Fall back to the dimension families we were handed, NOT just
            # the text ones: a datetime column is a valid grouping key and
            # must not be missing from "Group by" simply because it is not
            # object dtype.
            self._group_cols = list(self._cat_cols) + [
                c for c in self._dt_cols if c not in self._cat_cols]
    def _ensure_context(self):
        """Ensure context."""
        pass
    def _build(self):
        """Build the widget."""
        pass
    def build_generate(self):
        """Build generate."""
        return QWidget()
    def build_layout(self):
        """Build layout."""
        return QWidget()
    def build_typography(self):
        """Build typography."""
        return QWidget()
    def action_button(self):
        """Perform action button."""
        return getattr(self, 'btn_action', None)
    def set_action_state(self, text=None, enabled=True):
        """Set action state."""
        btn = getattr(self, 'btn_action', None)
        if btn is None:
            return
        if text is not None:
            btn.setText(text)
        btn.setEnabled(bool(enabled))
    def _mark_dirty(self, emit=True):
        """Mark dirty."""
        self._dirty = True
        if emit and not getattr(self, "_suppress", False):
            try:
                self.values_changed.emit(dict(self._pending))
            except Exception:
                pass
    def collect_values(self):
        """Collect values."""
        return {}
    def collect_layout(self):
        """Collect layout."""
        return dict(self._layout_opts)
    def collect_typography(self):
        """Collect typography."""
        return dict(self._typo_opts)
    def prefill(self, values):
        """Perform prefill."""
        pass
    def prefill_layout(self, values):
        """Perform prefill layout."""
        pass
    def prefill_typography(self, values):
        """Perform prefill typography."""
        pass
    def dirty(self):
        """Perform dirty."""
        return self._dirty
    def reset_dirty(self):
        """Reset dirty."""
        self._dirty = False
    def _mask_rows(self, root, labels):
        """Delete the rows whose label text is in *labels*.

        Shared by every type that inherits the template and then offers LESS
        than it (see ``CorrelationSettings`` / ``CategoricalSettings`` and
        ``extra/CHART_IMPLEMENTATION_RULES.md``). Removing the row outright
        instead of hiding it takes the control out of the layout entirely, so
        it cannot be reached by tab order, by a stray focus change, or by a
        later prefill.

        Both row styles are handled: a ``grid_row`` (label + widget, matched
        via the section-role QLabel) and a ``_check_row`` checkbox (matched on
        the checkbox text itself -- "Show border" has no separate label).
        """
        wanted = {str(t).strip() for t in labels}
        seen = set()
        for w in list(root.findChildren(QWidget)):
            try:
                rk = w.property('row_key')
                if not rk or str(rk).strip() not in wanted:
                    continue
                if id(w) in seen:
                    continue
                seen.add(id(w))
                self._detach_row(w)
            except Exception:
                continue
        for lbl in list(root.findChildren(QLabel)):
            try:
                if (str(lbl.property('theme_role')) != 'section'
                        or lbl.text().strip() not in wanted):
                    continue
                row = lbl.parentWidget()
                if row is None or id(row) in seen:
                    continue
                seen.add(id(row))
                self._detach_row(row)
            except Exception:
                continue
        for box in list(root.findChildren(QCheckBox)):
            try:
                if box.text().strip() not in wanted:
                    continue
                row = box.parentWidget()
                if row is None or id(row) in seen:
                    continue
                seen.add(id(row))
                self._detach_row(row)
            except Exception:
                continue
    @staticmethod
    def _detach_row(row):
        """Unparent *row* from its layout and schedule it for deletion."""
        lay = row.layout()
        if lay is not None:
            while lay.count():
                item = lay.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.setParent(None)
                    w.deleteLater()
        row.setParent(None)
        row.deleteLater()

    # -- Shared layout-column access ---------------------------------------
    # A builder that inherits the template's Layout tab and then ADDS its own
    # type-specific rows must put them in the column that already exists, not in
    # a third one. These two helpers let it do that without duplicating
    # tree-walking per type.

    def _option_columns(self, root):
        """The Layout tab's option columns, left to right.

        Located by the marker the template puts on each column (the ``grid_row``
        / check-row widgets that hold them are children of the column itself),
        and returned innermost-column-first would be fragile, so they come back
        in visual order: the first is the left-hand column.
        """
        out = []
        try:
            for w in root.findChildren(QWidget):
                if w.property('option_column'):
                    out.append(w)
        except Exception:
            return []
        # ``findChildren`` is a depth-first walk, which for this tree is already
        # left-to-right, but sort on x to be certain rather than assumed.
        def _x(w):
            try:
                return w.mapTo(root, QPoint(0, 0)).x()
            except Exception:
                return 0
        out.sort(key=_x)
        return out

    def _drop_empty_option_columns(self, root):
        """Remove option columns left with no rows after masking.

        Masking removes rows but leaves the column widget (and its stretch
        share) behind, so a Typography/Layout tab that inherits the template
        and then drops every row of a column renders that column as a dead
        gap consuming a third (or half) of the pane. Detaching empty columns
        lets the survivors expand into the freed width instead.
        """
        try:
            cols = self._option_columns(root)
        except Exception:
            cols = []
        if len(cols) < 2:
            return 0
        removed = 0
        for col in list(cols):
            lay = col.layout()
            if lay is None:
                continue
            has_row = False
            for i in range(lay.count()):
                item = lay.itemAt(i)
                if item is None or item.spacerItem() is not None:
                    continue
                w = item.widget()
                if w is not None:
                    has_row = True
                    break
            if has_row:
                continue
            parent = col.parentWidget()
            if parent is not None and parent.layout() is not None:
                parent.layout().removeWidget(col)
            col.setParent(None)
            col.deleteLater()
            removed += 1
        return removed

    def _layout_option_column(self, root):
        """The right-hand Layout option column -- where extra rows belong."""
        cols = self._option_columns(root)
        return cols[-1] if cols else None

    def _option_insert_index(self, column):
        """Row index that appends just above a column's trailing stretch.

        The shared columns end with ``addStretch()``, so inserting at the
        spacer keeps the new rows grouped with the other options rather than
        dropping them below the filler.
        """
        lay = column.layout()
        for i in range(lay.count()):
            if lay.itemAt(i).spacerItem() is not None:
                return i
        return lay.count()

    def _add_option_row(self, root, row, column_index=-1):
        """Insert *row* into the Layout tab's option *column_index*.

        Returns True when it landed. Used by every builder that extends the
        template's Layout tab with its own type-specific options.
        """
        cols = self._option_columns(root)
        if not cols:
            return False
        try:
            column = cols[column_index]
            column.layout().insertWidget(self._option_insert_index(column), row)
            return True
        except Exception:
            log.debug("could not add the option row to the layout column",
                      exc_info=True)
            return False

def restyle_tree(root):
    """Re-apply theme styles to tree."""
    try:
        from desktop.theme import current_mode
        mode = current_mode()
    except Exception:
        mode = "light"
    auto_ink = '#f8fafc' if mode == 'dark' else '#111827'
    try:
        for w in root.findChildren(QWidget):
            try:
                role = w.property('theme_role')
            except Exception:
                role = None
            if role == 'section':
                w.setStyleSheet(group_label_style())
            elif role == 'label':
                w.setStyleSheet(label_style())
            elif role == 'preview':
                args = getattr(w, '_preview_font_args', None)
                if args:
                    apply_preview_font(w, *args)
                else:
                    w.setStyleSheet(label_style())
            elif role == 'swatch':
                try:
                    fn = getattr(w, '_retint', None)
                    if callable(fn):
                        val = str(getattr(w, '_color_value', None) or w.text() or '').strip()
                        if val.lower() in ('', 'auto', 'none'):
                            fn('auto')
                        else:
                            fn(val)
                except Exception:
                    pass
    except Exception:
        pass


def apply_palette_swatches(combo: QComboBox, palettes: dict | None = None) -> None:
    """Attach compact 5-color swatch icons to each palette entry in *combo*.

    The first two swatches correspond to Primary (Y1) and Secondary (Y2) series
    in dual-axis charts, letting users judge contrast directly from the dropdown.
    """
    if combo is None:
        return
    try:
        if palettes is None:
            from modules.charts import PALETTES as _PALETTES
            palettes = _PALETTES
    except Exception:
        return
    if not isinstance(palettes, dict) or not palettes:
        return
    swatches = 5
    dot = 9
    gap = 2
    w = swatches * dot + (swatches - 1) * gap + 4
    h = 14
    combo.setIconSize(QSize(w, h))
    for idx in range(combo.count()):
        name = combo.itemText(idx)
        cols = palettes.get(name)
        if not cols:
            continue
        pm = QPixmap(w, h)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing, True)
        for j, hex_c in enumerate(list(cols)[:swatches]):
            c = QColor(str(hex_c))
            if not c.isValid():
                continue
            x = 2 + j * (dot + gap)
            y = (h - dot) // 2
            painter.setPen(QColor(255, 255, 255, 110) if j < 2 else QColor(0, 0, 0, 55))
            painter.setBrush(c)
            painter.drawRoundedRect(x, y, dot, dot, 2.5, 2.5)
        painter.end()
        combo.setItemIcon(idx, QIcon(pm))
    if not combo.toolTip():
        combo.setToolTip(
            "Choose a color palette. The first 2 swatches map to Primary (Y1) "
            "and Secondary (Y2) series on dual-axis charts."
        )
