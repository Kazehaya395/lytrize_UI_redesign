"""Categorical bar settings -- follows the Statistical template exactly.

Design note (why this subclasses StatisticalSettings):
    Same approach as ``distribution.py`` / ``correlation.py``: the three tabs
    are built from the shared helpers with the shared constants, the
    type-agnostic rows come from the template, and only the tabs that
    genuinely differ are touched. See ``extra/CHART_IMPLEMENTATION_RULES.md``.

    * Generate -- rebuilt, because the categorical form has nine controls in
      the panel's order (single-selects, not the template's multi-select
      metrics): the old panel's eight plus Sort by, which was added after the
      initial migration and stays. They flow across the pane (``base.FlowGrid``): as many per
      line as fit, every line filled edge to edge, the remainder wrapped onto
      the next line at the left. The old panel's ``st.columns(8)`` did the
      same thing -- a fixed three-per-row grid filled only the left third of
      the tab and made the page taller than the pane it sat in.
    * Layout -- the template's page, plus two rows (dual-axis right label,
      Line width). Nothing is masked: this chart really does draw a legend
      (the Secondary Y-Axis overlay is a second series), and the legend /
      colour-bar / colour-scale settings are one shared setting across every
      chart that draws a key, so Legend title, Legend position and Show
      border stay.
    * Typography -- inherited unchanged, legend group included.

Feature reference (old codebase -- names/types/ranges/defaults only, never
the Streamlit grouping):

    Generate panel (``analysis/__init__.py``, the ``categorical`` branch of
    ``_render_config_panel_body``) renders these columns in this order::

        Dimension | Metric | Aggregation | \\U0001f4ca Direction | Top N |
        Secondary Y-Axis | Secondary Agg | Palette

    ``_WIDGET_SPEC["categorical"]`` declares x/y as lists (the runner loops
    over dimensions x metrics and emits one chart per combination).

    It ALSO gained a Sort by control after the initial migration (agreed
    and kept): it is wired end-to-end -- the panel collects ``sort_by``,
    prefill accepts both ``sort_by`` and the WIDGET_SPEC name ``sort``, and
    the service normalises ``sort_by`` -> ``sort`` before dispatch. So the
    form renders nine controls; Sort by sits between Direction and Top N.

    ``CHART_TYPE_SETTINGS["categorical"]`` says ``has_axes=True`` and
    ``has_legend=False``, but that flag describes the old Streamlit panel, not
    the chart: the runner draws a SECOND series (the Secondary Y-Axis overlay)
    and Plotly puts a legend on screen for it, so the legend rows really do
    change this figure. Legend / colour-bar / colour-scale settings are one
    shared setting across the supported charts, so they are kept here; masking
    them was reported as "again you left legends setting ... what done in
    previous charts". Layout is therefore the template's page plus the two
    rows below (the dual-axis label and Line width), with nothing removed, and
    Typography is inherited as-is.

    ``_CONTROL_META``: ``line_width`` slider 1..10 default 2 step 1. It sizes
    the Secondary Y-Axis overlay line (the runner draws it with
    ``mode="lines+markers"``); a bar-only figure has no line trace, exactly as
    in the old app. ``bar_gap`` 0..1 default 0.28 -- the template's shared
    Bar gap row is kept as built (same default) so the sibling types stay on
    one slider.

    The old Layout panel shows THREE axis fields for this type --
    ``X-axis | Y-axis (left) | Y-axis (right)`` -- because it is dual-axis
    capable (old ``chart_settings`` renders the trio whenever
    ``is_dual_axis_chart(fig)``); the third field writes ``y2_label``.
"""
from __future__ import annotations
from PySide6.QtWidgets import QWidget, QVBoxLayout, QComboBox, QLineEdit, QSpinBox, QLabel, QCheckBox
from .base import (hint_label, cap_widget, slider_with_readout, GEN_W,
                   HINT_GAP, page_root, section_box, grid_row, FlowGrid)
from .statistical import StatisticalSettings, NONE_SENTINEL

try:
    from services.analysis_service import AGG_FUNCS as _AGG_FUNCS
    AGGS = list(_AGG_FUNCS.keys())
except Exception:  # pragma: no cover - fallback keeps the form buildable
    _AGG_FUNCS = None
    AGGS = ['Avg', 'Sum', 'Median', 'Count', 'Min', 'Max']

# GEN_W (the compact Generate field width) comes from ``.base`` now, so the
# flow grid's minimum column width cannot drift from it.
# The old panel's Direction choices (verbatim labels).
DIRECTIONS = ['Vertical (Column chart)', 'Horizontal (Bar chart)']
SORTS = ['Value (Desc)', 'Value (Asc)', 'Category (A-Z)', 'Category (Z-A)']

class CategoricalSettings(StatisticalSettings):
    """Generate + Layout + Typography settings for the categorical type."""

    def _build(self):
        """Build the widget."""
        super()._build()
        # The template's x/y/pending shape does not describe this form: the
        # dimension and the metric are each a single column (the runner still
        # receives one-element lists, per WIDGET_SPEC), and the scalar
        # controls have no template equivalent at all.
        self._pending = {'x': [], 'y': [], 'agg': AGGS[0], 'sort_by': SORTS[0],
                         'top_n': 0, 'direction': DIRECTIONS[0], 'dual_y': '',
                         'dual_y_agg': AGGS[0], 'palette': None}
        # New categorical charts default value labels OFF (the shared
        # template defaults them on for every type; this type opts out).
        # A saved recipe's stored choice is restored by prefill_layout,
        # so forcing the default here only affects brand-new charts.
        self._layout_opts['show_value_labels'] = False

    # -- Generate ----------------------------------------------------------
    def _combo_section(self, title, hint, items, current, on_change):
        """One Generate slot: a 210px combo inside the shared section box."""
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
        """Build generate."""
        self._build()
        root, rl = page_root()
        rl.addWidget(hint_label('Adjust options below. All selections are live — no submit needed until Generate.'))
        # Eight slots in the old panel's order (Palette last, as in every
        # sibling type), flowed across the pane: as many per line as fit, the
        # rest wrapped onto the next line at the left (``base.FlowGrid``).
        flow = FlowGrid()

        # -- Slots 1-3: Dimension | Metric | Aggregation --------------------
        # Dimension is required (the old selectbox had no "None" entry): it
        # is the column the chart is grouped by. Metric is optional -- the old
        # help text says so and the runner falls back to value counts -- so it
        # carries a BLANK first entry rather than the literal word "None".
        dims = list(self._group_cols or [])
        box, self._combo_dim = self._combo_section(
            'Dimension', 'Column to split the data by',
            dims if dims else [''], dims[0] if dims else '', self._on_dim)
        flow.add_section(box)
        nums = list(self._num_cols or [])
        metric_items = [NONE_SENTINEL] + nums
        box, self._combo_metric = self._combo_section(
            'Metric', 'Value to aggregate (optional)',
            metric_items, nums[0] if nums else NONE_SENTINEL, self._on_metric)
        flow.add_section(box)
        box, self._combo_agg = self._combo_section(
            'Aggregation', 'How to combine multiple metric values',
            AGGS, AGGS[0], self._on_agg)
        flow.add_section(box)

        # -- Slots 4-6: Direction | Sort by | Top N | Secondary Y-Axis ------
        box, self._combo_dir = self._combo_section(
            '\U0001f4ca Direction', 'Vertical = column chart. Horizontal = bar chart.',
            DIRECTIONS, DIRECTIONS[0], self._on_direction)
        flow.add_section(box)
        box, self._combo_sort = self._combo_section(
            'Sort by', 'Order categories by value or name',
            SORTS, self._pending.get('sort_by') or SORTS[0], self._on_sort)
        flow.add_section(box)
        tbox = QWidget()
        tl = QVBoxLayout(tbox)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(HINT_GAP)
        self._spin_topn = QSpinBox()
        cap_widget(self._spin_topn, GEN_W)
        self._spin_topn.setRange(*TOP_N_RANGE)
        self._spin_topn.setSingleStep(1)
        self._spin_topn.setValue(int(self._pending.get('top_n', 0) or 0))
        self._spin_topn.valueChanged.connect(self._on_topn)
        tl.addWidget(self._spin_topn)
        tl.addStretch()
        flow.add_section(section_box('Top N', tbox, 'Max bars (0 = show all; > 0 folds rest into Other)'))
        box, self._combo_dual = self._combo_section(
            'Secondary Y-Axis', 'None = disabled.',
            [NONE_SENTINEL] + nums, NONE_SENTINEL, self._on_dual_y)
        flow.add_section(box)

        # -- Slot 7: Secondary Agg (Palette lives in Layout Options) --------
        box, self._combo_dual_agg = self._combo_section(
            'Secondary Agg', 'Aggregation for secondary Y-axis metric',
            AGGS, AGGS[0], self._on_dual_agg)
        flow.add_section(box)
        self._pending.setdefault('palette', self._layout_opts.get('palette') or 'Auto (Theme)')

        rl.addWidget(flow)
        rl.addStretch()
        # The combos above defaulted themselves; record what is on screen so
        # collect_values() agrees with the widgets even before any edit.
        self._sync_pending()
        return root

    def _sync_pending(self):
        """Pull every Generate control's current value into ``_pending``."""
        try:
            self._on_dim(self._combo_dim.currentText())
            self._on_metric(self._combo_metric.currentText())
            self._on_agg(self._combo_agg.currentText())
            self._on_direction(self._combo_dir.currentText())
            if hasattr(self, '_combo_sort'):
                self._on_sort(self._combo_sort.currentText())
            self._on_topn(int(self._spin_topn.value()))
            self._on_dual_y(self._combo_dual.currentText())
            self._on_dual_agg(self._combo_dual_agg.currentText())
            self._sync_dual_y_controls()
        except Exception:
            pass

    # -- Generate handlers -------------------------------------------------
    def _on_dim(self, text):
        """Handle the dim event."""
        self._pending['x'] = [text] if text else []
        self._mark_dirty(emit=True)

    def _on_metric(self, text):
        """Handle the metric event."""
        self._pending['y'] = [text] if text else []
        self._mark_dirty(emit=True)

    def _on_agg(self, text):
        """Handle the agg event."""
        self._pending['agg'] = text if text in AGGS else AGGS[0]
        self._mark_dirty(emit=True)

    def _on_sort(self, text):
        """Handle the sort event."""
        self._pending['sort_by'] = text if text in SORTS else SORTS[0]
        self._mark_dirty(emit=True)

    def _on_topn(self, value):
        """Handle the topn event."""
        self._pending['top_n'] = int(value)
        self._mark_dirty(emit=True)

    def _on_direction(self, text):
        """Handle the direction event."""
        self._pending['direction'] = text if text in DIRECTIONS else DIRECTIONS[0]
        self._mark_dirty(emit=True)

    def _sync_dual_y_controls(self):
        """Enable secondary-axis controls only when Secondary Y-Axis is set."""
        has_dual = bool(self._pending.get('dual_y'))
        for attr in ('_combo_dual_agg', '_le_y2', '_lw_spin', '_lw_slider'):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.setEnabled(has_dual)
                except RuntimeError:
                    pass

    def _on_dual_y(self, text):
        """Handle the dual y event."""
        self._pending['dual_y'] = text if text else ''
        self._sync_dual_y_controls()
        self._mark_dirty(emit=True)

    def _on_dual_agg(self, text):
        """Handle the dual agg event."""
        self._pending['dual_y_agg'] = text if text in AGGS else AGGS[0]
        self._mark_dirty(emit=True)

    def collect_values(self):
        """Collect values."""
        p = self._pending
        return {'x': list(p.get('x') or []),
                'y': list(p.get('y') or []),
                'agg': str(p.get('agg') or AGGS[0]),
                'sort_by': str(p.get('sort_by') or SORTS[0]),
                'top_n': int(p.get('top_n') or 0),
                'direction': str(p.get('direction') or DIRECTIONS[0]),
                'dual_y': str(p.get('dual_y') or ''),
                'dual_y_agg': str(p.get('dual_y_agg') or AGGS[0]),
                'palette': p.get('palette')}

    def prefill(self, values):
        """Perform prefill."""
        _prev_suppress = getattr(self, '_suppress', False)
        self._suppress = True
        try:
            v = values or {}
            dims = list(self._group_cols or [])
            nums = list(self._num_cols or [])
            x_want = [c for c in _as_list(v.get('x')) if c in dims]
            if not x_want and dims:
                # Required control: a saved chart with no (valid) dimension falls
                # back to the first one, exactly like the combo's own default, so
                # the widget and collect_values() can never disagree.
                x_want = [dims[0]]
            y_want = [c for c in _as_list(v.get('y')) if c in nums]
            dual = str(v.get('dual_y') or '')
            # The same column may not appear twice (the config builder also
            # guards this): a secondary axis duplicating the primary is nonsense.
            dual = dual if (dual in nums and dual not in y_want) else ''
            agg = str(v.get('agg') or '')
            agg = agg if agg in AGGS else AGGS[0]
            d_agg = str(v.get('dual_y_agg') or '')
            d_agg = d_agg if d_agg in AGGS else AGGS[0]
            direction = str(v.get('direction') or '')
            direction = direction if direction in DIRECTIONS else DIRECTIONS[0]
            sort_by = str(v.get('sort_by') or v.get('sort') or SORTS[0])
            sort_by = sort_by if sort_by in SORTS else SORTS[0]
            try:
                top_n = int(v.get('top_n') or 0)
            except Exception:
                top_n = 0
            top_n = max(TOP_N_RANGE[0], min(TOP_N_RANGE[1], top_n))
            pals = list(self._palette_names or ['Default'])
            pal = v.get('palette')
            pal = pal if pal in pals else (pals[0] if pals else None)
            try:
                self._pending.update({'x': x_want, 'y': y_want, 'agg': agg,
                                      'sort_by': sort_by,
                                      'top_n': top_n, 'direction': direction,
                                      'dual_y': dual, 'dual_y_agg': d_agg,
                                      'palette': pal})
            except Exception:
                pass
            self._push_prefill()
            self._sync_layout_palette_widget(self._pending.get('palette'))
        finally:
            self._suppress = _prev_suppress

    def _push_prefill(self):
        """Snap the widgets to ``_pending`` (if the Generate page exists)."""
        x0 = (self._pending.get('x') or [''])[0]
        y0 = (self._pending.get('y') or [''])[0]
        for attr, value in (('_combo_dim', x0),
                            ('_combo_metric', y0),
                            ('_combo_agg', self._pending.get('agg')),
                            ('_combo_dir', self._pending.get('direction')),
                            ('_combo_sort', self._pending.get('sort_by')),
                            ('_combo_dual', self._pending.get('dual_y')),
                            ('_combo_dual_agg', self._pending.get('dual_y_agg')),
                            ('_combo_palette', self._pending.get('palette'))):
            try:
                w = getattr(self, attr, None)
                if w is None:
                    continue
                w.blockSignals(True)
                idx = w.findText(str(value if value is not None else ''))
                w.setCurrentIndex(idx if idx >= 0 else 0)
                w.blockSignals(False)
            except Exception:
                pass
        try:
            w = getattr(self, '_spin_topn', None)
            if w is not None:
                w.blockSignals(True)
                w.setValue(int(self._pending.get('top_n', 0) or 0))
                w.blockSignals(False)
        except Exception:
            pass

    # -- Layout ------------------------------------------------------------
    def build_layout(self):
        """Template Layout rows + the dual-axis label + Line width, minus
        the legend rows and the border toggle (has_legend=False and no
        colour bar, so both would be dead controls)."""
        root = super().build_layout()
        self._mask_rows(root, ("show_value_labels", "bar_mode", "bar_opacity"))
        try:
            self._le_title.setPlaceholderText('Mean <metric> by <dimension>')
        except Exception:
            pass
        # -- Y-axis (left) / Y-axis (right): the old panel renders three axis
        #    fields for this type because it can carry a secondary axis.
        row_y = self._le_y.parentWidget()
        lay_y = row_y.parentWidget().layout() if row_y.parentWidget() is not None else None
        if lay_y is not None:
            for lbl in row_y.findChildren(QLabel):
                if (str(lbl.property('theme_role')) == 'section'
                        and lbl.text().strip() == 'Y-axis'):
                    lbl.setText('Y-axis (left)')
                    break
            self._le_y2 = QLineEdit(str(self._layout_opts.get('y2_label', '') or ''))
            self._le_y2.textChanged.connect(lambda t: self._set_layout(y2_label=t))
            lay_y.insertWidget(lay_y.indexOf(row_y) + 1,
                               grid_row('Y-axis (right)', self._le_y2))
        # -- Line width (for secondary Y-axis line overlay), placed directly
        #    above Bar gap now that Bar mode / Bar opacity are masked.
        lw = slider_with_readout(LINE_WIDTH_RANGE[0], LINE_WIDTH_RANGE[1],
                                 int(self._layout_opts.get('line_width',
                                                           LINE_WIDTH_DEFAULT)),
                                 is_int=True, step=1)
        self._lw_slider = lw._as_slider
        self._lw_spin = lw._as_spin
        try:
            self._lw_spin.valueChanged.connect(lambda v: self._set_layout(line_width=int(v)))
        except Exception:
            pass
        lw_row = grid_row('Line width', lw, row_key='line_width')
        inserted_lw = False
        gap_wrap = self._gap_spin.parentWidget() if getattr(self, '_gap_spin', None) is not None else None
        gap_row = gap_wrap.parentWidget() if gap_wrap is not None else None
        lay_r = gap_row.parentWidget().layout() if (gap_row is not None and gap_row.parentWidget() is not None) else None
        if lay_r is not None:
            idx_gap = lay_r.indexOf(gap_row)
            if idx_gap >= 0:
                lay_r.insertWidget(idx_gap, lw_row)
                inserted_lw = True
        if not inserted_lw:
            self._add_option_row(root, lw_row, column_index=1)
        # Single Value labels toggle drives BOTH primary bars and secondary line/axis overlay
        self._ck_primary_values = QCheckBox('Show value labels')
        _init_vl = bool(self._layout_opts.get(
            'show_value_labels',
            self._layout_opts.get('primary_show_value_labels', False)))
        self._ck_primary_values.setChecked(_init_vl)
        self._ck_secondary_values = QCheckBox('Secondary Y-axis labels')
        self._ck_secondary_values.setChecked(_init_vl)
        self._ck_secondary_values.setVisible(False)
        def _on_values_toggled(value: bool) -> None:
            flag = bool(value)
            self._ck_secondary_values.blockSignals(True)
            self._ck_secondary_values.setChecked(flag)
            self._ck_secondary_values.blockSignals(False)
            self._set_layout(
                show_value_labels=flag,
                primary_show_value_labels=flag,
                secondary_show_value_labels=flag,
            )
            cb_lpos = getattr(self, '_cb_lpos', None)
            if cb_lpos is not None:
                try:
                    cb_lpos.setEnabled(flag)
                except RuntimeError:
                    pass
            self._sync_cat_value_label_typo()
        self._ck_primary_values.toggled.connect(_on_values_toggled)
        self._ck_secondary_values.toggled.connect(lambda value: self._set_layout(
            secondary_show_value_labels=bool(value)))
        self._add_option_row(root, grid_row('Value labels', self._ck_primary_values), column_index=1)

        # Units & Decimals are inherited from StatisticalSettings.build_layout().
        # Kept hidden so a single Value labels toggle governs both single and dual-axis charts.
        self._row_secondary_labels = grid_row('Secondary labels', self._ck_secondary_values)
        self._row_secondary_labels.setVisible(False)
        self._add_option_row(root, self._row_secondary_labels, column_index=1)
        self._sync_dual_y_controls()
        cb_lpos = getattr(self, '_cb_lpos', None)
        if cb_lpos is not None:
            cb_lpos.setEnabled(bool(self._ck_primary_values.isChecked()))
        # Legend title / Legend position / Show border are deliberately NOT
        # masked here. The categorical runner draws a second series (the
        # Secondary Y-Axis overlay) and Plotly legends it, so a legend really
        # is on screen -- and the legend / colour-bar / colour-scale rows are
        # one shared setting across the supported charts, so a chart that
        # draws a key gets them all. See the module docstring.
        return root

    def prefill_layout(self, values):
        """Perform prefill layout."""
        super().prefill_layout(values)
        # Prefill blocks signals on the Generate combo; keep the hidden
        # secondary-label row hidden so one toggle governs both axes.
        row = getattr(self, '_row_secondary_labels', None)
        if row is not None:
            try:
                row.setVisible(False)
            except RuntimeError:
                # A rebuilt settings page may leave Python's reference to the
                # prior Qt widget alive after its C++ object has been deleted.
                pass
        _vl = self._layout_opts.get('show_value_labels')
        if _vl is None:
            _vl = self._layout_opts.get('primary_show_value_labels', False)
        for attr, key, fallback_key in (
            ('_ck_primary_values', 'primary_show_value_labels', 'show_value_labels'),
            ('_ck_secondary_values', 'secondary_show_value_labels', 'show_value_labels'),
        ):
            try:
                w = getattr(self, attr, None)
                if w is None:
                    continue
                w.blockSignals(True)
                w.setChecked(bool(_vl))
                w.blockSignals(False)
            except RuntimeError:
                pass
        fmt = dict(self._layout_opts.get('number_format') or {})
        try:
            units = getattr(self, '_cb_num_units', None)
            if units is not None:
                units.blockSignals(True)
                units.setCurrentText(_number_unit_label(fmt.get('units')))
                units.blockSignals(False)
        except Exception:
            pass
        try:
            decimals = getattr(self, '_sb_decimals', None)
            if decimals is not None:
                raw = fmt.get('decimals')
                decimals.blockSignals(True)
                decimals.setValue(NUMBER_DECIMALS_AUTO if raw in (None, '', 'auto')
                                  else int(raw))
                decimals.blockSignals(False)
        except Exception:
            pass
        for attr, key, dflt in (('_le_y2', 'y2_label', ''),
                                ('_lw_spin', 'line_width', LINE_WIDTH_DEFAULT)):
            try:
                w = getattr(self, attr, None)
                if w is None:
                    continue
                w.blockSignals(True)
                if attr == '_le_y2':
                    w.setText(str(self._layout_opts.get(key, dflt) or ''))
                else:
                    w.setValue(int(self._layout_opts.get(key, dflt)))
                w.blockSignals(False)
            except Exception:
                pass


    def build_typography(self):
        """Shared Typography tab plus bar value-label size & color."""
        root = super().build_typography()
        cols = self._option_columns(root)
        if cols:
            col_lay = cols[-1].layout()
            idx = self._option_insert_index(cols[-1])
            vl_sz = slider_with_readout(8, 28, int(self._typo_opts.get("value_label_size", 11)))
            self._vls_spin = vl_sz._as_spin
            self._vls_spin.valueChanged.connect(lambda v: self._set_typo(value_label_size=int(v)))
            col_lay.insertWidget(idx, grid_row("Value label size", vl_sz, 120, row_key="value_label_size"))
            vl_col_row, self._ck_vl_auto, self._sw_vl_col = self._auto_color_control(
                "value_label_color", "Value label color", 120
            )
            col_lay.insertWidget(idx + 1, vl_col_row)
            self._sync_cat_value_label_typo()
        return root

    def _sync_cat_value_label_typo(self):
        ck = getattr(self, "_ck_primary_values", None)
        try:
            enabled = bool(ck.isChecked()) if ck is not None else bool(self._layout_opts.get("show_value_labels", False))
        except RuntimeError:
            enabled = bool(self._layout_opts.get("show_value_labels", False))
        for attr in ("_vls_spin", "_ck_vl_auto", "_sw_vl_col"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.setEnabled(enabled and not (attr == "_sw_vl_col" and getattr(self, "_ck_vl_auto", None) and self._ck_vl_auto.isChecked()))
                except RuntimeError:
                    pass

    def prefill_typography(self, values):
        super().prefill_typography(values)
        _prev_suppress = getattr(self, "_suppress", False)
        self._suppress = True
        try:
            sp = getattr(self, "_vls_spin", None)
            if sp is not None:
                try:
                    val = int(self._typo_opts.get("value_label_size", 11))
                    sp.blockSignals(True)
                    sp.setValue(val)
                    if hasattr(sp, "_sync_slider"):
                        sp._sync_slider(val)
                    sp.blockSignals(False)
                except Exception:
                    pass
            ck = getattr(self, "_ck_vl_auto", None)
            sw = getattr(self, "_sw_vl_col", None)
            if ck is not None and sw is not None:
                try:
                    cval = str(self._typo_opts.get("value_label_color", "auto") or "auto")
                    is_auto = (cval.lower() == "auto")
                    ck.blockSignals(True)
                    ck.setChecked(is_auto)
                    ck.blockSignals(False)
                    if hasattr(sw, "_retint"):
                        sw._retint("auto" if is_auto else cval)
                except Exception:
                    pass
            self._sync_cat_value_label_typo()
        finally:
            self._suppress = _prev_suppress

    def collect_typography(self):
        opts = super().collect_typography()
        sp = getattr(self, "_vls_spin", None)
        if sp is not None:
            try:
                opts["value_label_size"] = int(sp.value())
            except Exception:
                pass
        ck = getattr(self, "_ck_vl_auto", None)
        sw = getattr(self, "_sw_vl_col", None)
        if ck is not None and sw is not None:
            try:
                opts["value_label_color"] = "auto" if ck.isChecked() else str(getattr(sw, "_color_value", sw.text()) or "auto")
            except Exception:
                pass
        self._typo_opts.update(opts)
        return dict(self._typo_opts)

    def collect_layout(self):
        """Collect layout."""
        opts = super().collect_layout()
        primary = getattr(self, '_ck_primary_values', None)
        secondary = getattr(self, '_ck_secondary_values', None)
        try:
            if primary is not None:
                flag = bool(primary.isChecked())
                opts['show_value_labels'] = flag
                opts['primary_show_value_labels'] = flag
                opts['secondary_show_value_labels'] = flag
        except RuntimeError:
            pass
        try:
            if secondary is not None and primary is None:
                opts['secondary_show_value_labels'] = bool(secondary.isChecked())
        except RuntimeError:
            pass
        fmt = self._collect_number_format()
        if fmt:
            opts['number_format'] = fmt
        return opts

    def _collect_number_format(self):
        """The Units/Decimals pair as the shared ``number_format`` layout key."""
        units = getattr(self, '_cb_num_units', None)
        decimals = getattr(self, '_sb_decimals', None)
        try:
            if units is None or decimals is None:
                return None
            place = int(decimals.value())
            label = str(units.currentText() or NUMBER_UNITS[0])
            return {'units': NUMBER_UNIT_KEYS.get(label.strip().lower(), 'auto'),
                    'decimals': 'auto' if place == NUMBER_DECIMALS_AUTO else place}
        except RuntimeError:
            return None
        except Exception:
            return None

    def _set_number_format(self, **kw):
        """Merge one field into ``number_format`` and live-apply it."""
        super()._set_number_format(**kw)

# Number format (K/M/B units + decimal places) for printed chart numbers.
# "Auto" is the old short form; the explicit units force one scale. The
# spinbox's special value is -1 so "Auto" is its own position rather than
# masquerading as "0 decimals" -- those two are different requests.
NUMBER_UNITS = ['Auto', 'Plain', 'Thousands (K)', 'Millions (M)', 'Billions (B)', 'Trillions (T)']
NUMBER_UNIT_KEYS = {'auto': 'auto', 'plain': 'none', 'thousands (k)': 'thousands',
                    'millions (m)': 'millions', 'billions (b)': 'billions',
                    'trillions (t)': 'trillions'}
# label <-> stored key, so a saved chart reopens on the option it was saved
# with. Without the inverse map a chart saved as "millions" reopened showing
# "Plain", because setCurrentText() was handed the stored key, not the label.
NUMBER_UNIT_LABELS = {NUMBER_UNIT_KEYS[lbl.lower()]: lbl for lbl in NUMBER_UNITS}


def _number_unit_label(stored) -> str:
    """Stored 'millions' -> display label 'Millions (M)'."""
    key = str(stored or 'auto').strip().lower()
    if key in NUMBER_UNIT_LABELS:
        return NUMBER_UNIT_LABELS[key]
    for label in NUMBER_UNITS:              # tolerate a label already
        if label.strip().lower() == key:
            return label
    return NUMBER_UNITS[0]
NUMBER_DECIMALS = (-1, 6)
NUMBER_DECIMALS_AUTO = -1

# line_width range/default from the old _CONTROL_META (slider 1..10, d=2).
LINE_WIDTH_RANGE = (1, 10)
LINE_WIDTH_DEFAULT = 2
# Top N: old number_input bounds (0..200, step 1, 0 = show all).
TOP_N_RANGE = (0, 200)


def _as_list(value):
    """Normalise a saved scalar/list widget value to a clean list."""
    if value in (None, ''):
        return []
    if isinstance(value, (list, tuple)):
        return [v for v in value if v not in (None, '')]
    return [value]
