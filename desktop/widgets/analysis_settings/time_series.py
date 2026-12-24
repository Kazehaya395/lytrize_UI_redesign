"""Time Series settings -- inherits the Statistical template, swaps bars for lines.

Feature reference (old codebase, ``chart_settings.py`` ``CHART_TYPE_SETTINGS``
and ``_CONTROL_META``; the old Streamlit grouping and "Advanced" popover are NOT
reproduced):

    "time_series": has_axes=True, has_legend=True,
    controls = [title, axes_labels, legend_labels, line_width, line_shape,
        show_markers, line_fill, show_value_labels];
    typography = [family, font_style, header, axis_title, axis_tick,
        legend_title, legend_item].

``CONTROLS_ADVANCED`` put [line_shape, line_fill] behind the old popover, so
those two become ordinary rows here. "Line width" was in the main view.

What is masked
--------------
The template's bar options. A time series draws lines, not bars, so "Bar mode"
and "Bar gap" are removed -- ``barmode``/``bargap`` do nothing on a scatter
trace. Everything else the template offers applies: both axis labels, the grid,
the legend, the value labels and the full typography set.

Why ``StatisticalSettings`` and not ``CategoricalSettings``
----------------------------------------------------------
Both are bar charts. The time-series form is a LINE chart, so inheriting the
line-shaped template and adding the line options is a smaller and clearer diff
than inheriting a bar builder and then removing its bar rows.

The Generate tab is written out rather than inherited, because a time series
needs single-choice Date / Metric fields plus a granularity, an aggregation and
a secondary axis -- none of which the template's dimension + metrics-list pair
can express, and all of which the service's ``time_series`` branch reads by
name.
"""
from __future__ import annotations
from PySide6.QtWidgets import QWidget, QVBoxLayout, QComboBox, QCheckBox, QLabel, QLineEdit
from .base import (hint_label, cap_widget, slider_with_readout, multi_select_combo,
                   page_root, section_box, grid_row, FlowGrid, GEN_W, HINT_GAP)
from .statistical import StatisticalSettings, NONE_SENTINEL
from .categorical import AGGS

# Old _CONTROL_META option lists for the line style and the area fill.
LINE_SHAPES = ["linear", "spline", "hv", "vh", "hvh", "vhv"]
LINE_FILLS = ["none", "tozeroy", "tozerox", "tonexty", "tonextx"]

try:
    from services.analysis_service import DATE_PARTS as _DATE_PART_MAP
    DATE_PARTS = list(_DATE_PART_MAP.keys())
except Exception:  # pragma: no cover - keeps the form buildable standalone
    DATE_PARTS = ["None", "Year", "Quarter", "Month (number)", "Month Name",
                  "Weekday Name", "Day", "Hour"]


class TimeSeriesSettings(StatisticalSettings):
    """Generate + Layout + Typography settings for the Time Series type."""

    def _build(self):
        """Build the widget."""
        super()._build()
        # The template's x/y/palette shape is wrong for a time series: the date
        # column is a single choice (a line needs one x), the metric is one
        # column, and there are three scalars the template has no field for.
        self._pending = {'x': None, 'y': [], 'date_part': DATE_PARTS[0],
                         'agg': AGGS[0], 'dual_y_ts': [],
                         'dual_y_agg': AGGS[0], 'palette': None}
        for attr in ('_combo_x', '_combo_y', '_combo_dpart', '_combo_agg',
                     '_combo_dual', '_combo_dualagg', '_combo_palette',
                     '_cb_lshape', '_cb_lfill', '_lw_spin', '_ck_markers'):
            if not hasattr(self, attr):
                setattr(self, attr, None)

    # -- Generate ----------------------------------------------------------
    def _combo_section(self, title, hint, items, current, on_change):
        """One Generate slot: a compact combo inside the shared section box."""
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(HINT_GAP)
        cb = QComboBox()
        cap_widget(cb, GEN_W)
        cb.addItems([str(i) for i in items])
        if 'palette' in str(title or '').lower():
            from desktop.widgets.analysis_settings.base import apply_palette_swatches
            apply_palette_swatches(cb)
        idx = cb.findText(str(current)) if current not in (None, '') else -1
        cb.setCurrentIndex(idx if idx >= 0 else 0)
        cb.currentTextChanged.connect(on_change)
        bl.addWidget(cb)
        bl.addStretch()
        return section_box(title, body, hint), cb

    def build_generate(self):
        """Date | Metric | Granularity | Aggregation | Secondary axis | Palette.

        The slots mirror the old time-series panel (screenshot ``time1.png``).
        The date pool is the DATETIME columns, not the whole dimension pool: a
        line chart's x axis has to be a time axis for the date-part grouping and
        the trend to mean anything.
        """
        self._build()
        root, rl = page_root()
        rl.addWidget(hint_label(
            'Adjust options below. All selections are live — no submit needed until Generate.'))
        flow = FlowGrid()

        dts = list(self._dt_cols or []) or list(self._group_cols or [])
        box, self._combo_x = self._combo_section(
            'Date', 'The datetime column for the x axis',
            dts if dts else [''], dts[0] if dts else '', self._on_x)
        flow.add_section(box)

        nums = list(self._num_cols or [])
        mbody = QWidget()
        ml = QVBoxLayout(mbody)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(HINT_GAP)
        self._combo_y = multi_select_combo(nums)
        cap_widget(self._combo_y, GEN_W)
        default_y = list(self._pending.get('y') or (nums[:1] if nums else []))
        try:
            self._combo_y.set_selection(default_y)
        except Exception:
            pass
        try:
            self._combo_y.selection_changed.connect(self._on_y)
        except Exception:
            pass
        ml.addWidget(self._combo_y)
        ml.addStretch()
        flow.add_section(section_box('Metrics', mbody, 'One or more numeric columns to plot over time'))

        box, self._combo_dpart = self._combo_section(
            'Granularity', 'None keeps the raw dates',
            DATE_PARTS, DATE_PARTS[0], self._on_date_part)
        flow.add_section(box)

        box, self._combo_agg = self._combo_section(
            'Aggregation', 'How to combine values in each period',
            AGGS, AGGS[0], self._on_agg)
        flow.add_section(box)

        dbody = QWidget()
        dl = QVBoxLayout(dbody)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(HINT_GAP)
        self._combo_dual = multi_select_combo(nums)
        cap_widget(self._combo_dual, GEN_W)
        default_dual = list(self._pending.get('dual_y_ts') or [])
        try:
            self._combo_dual.set_selection(default_dual)
        except Exception:
            pass
        try:
            self._combo_dual.selection_changed.connect(self._on_dual)
        except Exception:
            pass
        dl.addWidget(self._combo_dual)
        dl.addStretch()
        flow.add_section(section_box('Secondary Y-Axis', dbody, 'Optional metrics on the right Y-axis (empty = disabled)'))

        box, self._combo_dualagg = self._combo_section(
            'Secondary Agg', 'Aggregation for the secondary axis',
            AGGS, AGGS[0], self._on_dual_agg)
        flow.add_section(box)

        self._pending.setdefault('palette', self._layout_opts.get('palette') or 'Auto (Theme)')

        rl.addWidget(flow)
        rl.addStretch()
        self._sync_pending()
        return root

    @staticmethod
    def _norm_cols(raw) -> list[str]:
        if raw in (None, '', NONE_SENTINEL):
            return []
        if isinstance(raw, str):
            return [raw] if raw not in ('', NONE_SENTINEL) else []
        return [str(c) for c in raw if c not in (None, '', NONE_SENTINEL)]

    def _sync_pending(self):
        """Pull every Generate control's value into ``_pending``."""
        try:
            self._on_x(self._combo_x.currentText())
            if self._combo_y is not None:
                self._pending['y'] = list(self._combo_y.current_selected())
            self._on_date_part(self._combo_dpart.currentText())
            self._on_agg(self._combo_agg.currentText())
            if self._combo_dual is not None:
                self._pending['dual_y_ts'] = list(self._combo_dual.current_selected())
            self._on_dual_agg(self._combo_dualagg.currentText())
            self._sync_dual_y_controls()
        except Exception:
            pass

    # -- Generate handlers -------------------------------------------------
    def _on_x(self, text):
        """Handle the x event."""
        self._pending['x'] = str(text) if text else None
        self._mark_dirty(emit=True)

    def _on_y(self, cols):
        """Handle the y event."""
        self._pending['y'] = self._norm_cols(cols)
        self._mark_dirty(emit=True)

    def _on_date_part(self, text):
        """Handle the date part event."""
        self._pending['date_part'] = str(text)
        self._mark_dirty(emit=True)

    def _on_agg(self, text):
        """Handle the agg event."""
        self._pending['agg'] = str(text)
        self._mark_dirty(emit=True)

    def _sync_dual_y_controls(self):
        """Enable secondary-axis controls only when Secondary Y-Axis is non-empty."""
        has_dual = bool(self._pending.get('dual_y_ts'))
        for attr in ('_combo_dualagg', '_le_y2'):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.setEnabled(has_dual)
                except RuntimeError:
                    pass

    def _on_dual(self, cols):
        """Handle the dual event."""
        self._pending['dual_y_ts'] = self._norm_cols(cols)
        self._sync_dual_y_controls()
        self._mark_dirty(emit=True)

    def _on_dual_agg(self, text):
        """Handle the dual agg event."""
        self._pending['dual_y_agg'] = str(text)
        self._mark_dirty(emit=True)

    def _on_palette(self, text):
        """Handle the palette event."""
        self._pending['palette'] = str(text)
        self._layout_opts['palette'] = str(text)
        self._sync_layout_palette_widget(str(text))
        self._mark_dirty(emit=True)

    def collect_values(self):
        """The Generate values, keyed as the time-series service branch reads them."""
        p = self._pending
        y_vals = self._norm_cols(p.get('y'))
        dual_vals = self._norm_cols(p.get('dual_y_ts'))
        return {'x': p.get('x'), 'y': y_vals,
                'date_part': p.get('date_part', DATE_PARTS[0]),
                'agg': p.get('agg', AGGS[0]),
                'dual_y_ts': dual_vals,
                'dual_y_cols': dual_vals,
                'dual_y_agg': p.get('dual_y_agg', AGGS[0]),
                'palette': p.get('palette')}

    def prefill(self, values):
        """Restore a saved config, snapping each name to an option that exists.

        A chart saved against another dataset can name a column that is gone, so
        a stale name is skipped rather than displayed while still being returned
        by collect_values().
        """
        _prev_suppress = getattr(self, '_suppress', False)
        self._suppress = True
        try:
            v = values or {}
            p = self._pending
            raw_x = v.get('x', v.get('x_cols', ''))
            if isinstance(raw_x, (list, tuple)):
                raw_x = raw_x[0] if raw_x else ''
            p['x'] = raw_x or ''
            p['y'] = self._norm_cols(v.get('y', v.get('y_cols', [])))
            p['date_part'] = str(v.get('date_part') or DATE_PARTS[0])
            p['agg'] = str(v.get('agg') or AGGS[0])
            raw_dual = v.get('dual_y_cols', v.get('dual_y_ts', v.get('dual_y', v.get('dual_y_col', []))))
            p['dual_y_ts'] = self._norm_cols(raw_dual)
            p['dual_y_agg'] = str(v.get('dual_y_agg') or AGGS[0])
            p['palette'] = v.get('palette') or ''
            for attr, key, dflt in (('_combo_x', 'x', ''),
                                    ('_combo_dpart', 'date_part', DATE_PARTS[0]),
                                    ('_combo_agg', 'agg', AGGS[0]),
                                    ('_combo_dualagg', 'dual_y_agg', AGGS[0]),
                                    ('_combo_palette', 'palette', '')):
                w = getattr(self, attr, None)
                if w is None:
                    continue
                try:
                    w.blockSignals(True)
                    want = str(p.get(key) if p.get(key) is not None else dflt)
                    items = [w.itemText(i) for i in range(w.count())]
                    if want in items:
                        w.setCurrentText(want)
                    elif items:
                        w.setCurrentIndex(0)
                    w.blockSignals(False)
                except Exception:
                    pass
            for attr, key in (('_combo_y', 'y'), ('_combo_dual', 'dual_y_ts')):
                w = getattr(self, attr, None)
                if w is None:
                    continue
                try:
                    w.blockSignals(True)
                    w.set_selection(list(p.get(key) or []))
                    w.blockSignals(False)
                except Exception:
                    pass
            self._sync_layout_palette_widget(p.get('palette'))
        finally:
            self._suppress = _prev_suppress


    def _add_line_rows(self, root):
        """Append the line-style options to the shared Layout option column."""
        lw = slider_with_readout(1, 10, int(self._layout_opts.get("line_width", 2)))
        self._lw_spin = lw._as_spin
        try:
            self._lw_spin.valueChanged.connect(
                lambda v: self._set_layout(line_width=int(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row('Line width', lw))

        self._ck_markers = QCheckBox('Markers')
        self._ck_markers.setChecked(bool(self._layout_opts.get("show_markers", True)))
        self._ck_markers.toggled.connect(
            lambda v: self._set_layout(show_markers=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_markers))

        # -- The two options the old app put behind "Advanced" ---------------
        self._cb_lshape = QComboBox()
        cap_widget(self._cb_lshape, 200)
        self._cb_lshape.addItems(LINE_SHAPES)
        self._cb_lshape.setCurrentText(str(self._layout_opts.get("line_shape", "linear")))
        self._cb_lshape.currentTextChanged.connect(
            lambda t: self._set_layout(line_shape=t))
        self._add_option_row(root, grid_row('Line shape', self._cb_lshape))

        self._cb_lfill = QComboBox()
        cap_widget(self._cb_lfill, 200)
        self._cb_lfill.addItems(LINE_FILLS)
        self._cb_lfill.setCurrentText(str(self._layout_opts.get("line_fill", "none")))
        self._cb_lfill.currentTextChanged.connect(
            lambda t: self._set_layout(line_fill=t))
        self._add_option_row(root, grid_row('Fill', self._cb_lfill))

        self._cb_lstyle = QComboBox()
        cap_widget(self._cb_lstyle, 200)
        self._cb_lstyle.addItems(['solid', 'dashed', 'dotted'])
        self._cb_lstyle.setCurrentText(str(self._layout_opts.get('line_style', 'solid') or 'solid'))
        self._cb_lstyle.currentTextChanged.connect(lambda t: self._set_layout(discrete=True, line_style=t))
        self._add_option_row(root, grid_row('Line style', self._cb_lstyle, row_key='line_style'))

        ms = slider_with_readout(2, 16, int(self._layout_opts.get('marker_size', 6)))
        self._ms_spin = ms._as_spin
        self._ms_spin.valueChanged.connect(lambda v: self._set_layout(marker_size=int(v)))
        self._add_option_row(root, grid_row('Marker size', ms, row_key='marker_size'))
        self._ck_markers.toggled.connect(lambda v: self._ms_spin.setEnabled(bool(v)))
        self._ms_spin.setEnabled(bool(self._ck_markers.isChecked()))

        self._ck_connect_nulls = QCheckBox('Connect gaps')
        self._ck_connect_nulls.setChecked(bool(self._layout_opts.get('connect_nulls', False)))
        self._ck_connect_nulls.toggled.connect(lambda v: self._set_layout(connect_nulls=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_connect_nulls, row_key='connect_nulls'))

    _mask_number_format = False

    def build_layout(self):
        """The shared Layout tab plus the line options, minus the bar rows."""
        root = super().build_layout()
        masked = ("Bar mode", "Bar gap", "bar_opacity", "Units", "Decimals") if self._mask_number_format else ("Bar mode", "Bar gap", "bar_opacity")
        self._mask_rows(root, masked)
        try:
            y_row = self._le_y.parentWidget()
            for lbl in y_row.findChildren(QLabel):
                if lbl.text() == "Y-axis":
                    lbl.setText("Y-axis (left)")
                    break
            col_lay = y_row.parentWidget().layout()
            idx = col_lay.indexOf(y_row)
            self._le_y2 = QLineEdit(str(self._layout_opts.get("y2_label", "") or ""))
            self._le_y2.textChanged.connect(lambda t: self._set_layout(y2_label=t))
            col_lay.insertWidget(idx + 1, grid_row("Y-axis (right)", self._le_y2))
        except Exception:
            pass
        self._add_line_rows(root)
        return root

    def prefill_layout(self, values):
        super().prefill_layout(values)
        cb = getattr(self, '_cb_lstyle', None)
        if cb is not None:
            try:
                cb.blockSignals(True)
                cb.setCurrentText(str(self._layout_opts.get('line_style', 'solid') or 'solid'))
                cb.blockSignals(False)
            except Exception:
                pass
        ck = getattr(self, '_ck_connect_nulls', None)
        if ck is not None:
            try:
                ck.blockSignals(True)
                ck.setChecked(bool(self._layout_opts.get('connect_nulls', False)))
                ck.blockSignals(False)
            except Exception:
                pass
        ms_spin = getattr(self, '_ms_spin', None)
        ck_markers = getattr(self, '_ck_markers', None)
        if ms_spin is not None and ck_markers is not None:
            try:
                ms_spin.setEnabled(bool(ck_markers.isChecked()))
            except RuntimeError:
                pass

    def collect_layout(self):
        opts = super().collect_layout()
        cb = getattr(self, '_cb_lstyle', None)
        if cb is not None:
            try:
                opts['line_style'] = str(cb.currentText() or 'solid')
            except Exception:
                pass
        ck = getattr(self, '_ck_connect_nulls', None)
        if ck is not None:
            try:
                opts['connect_nulls'] = bool(ck.isChecked())
            except Exception:
                pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)
