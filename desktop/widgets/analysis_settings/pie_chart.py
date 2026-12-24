"""Pie & Donut settings -- inherits the Statistical template, masks what pie cannot use.

Feature reference (old codebase, ``chart_settings.py`` _CONTROL_META and
``CHART_TYPE_SETTINGS``, which is where the names/ranges/defaults below come
from -- the old app's Streamlit grouping and its "Advanced" popover are
deliberately NOT reproduced):

    "pie_chart": has_axes=False, has_legend=True,
    controls = [title, legend_labels, donut_hole, pie_textinfo, pull_slices,
        pie_rotation, pie_direction, pie_value_size, pie_value_color];
    typography = [family, font_style, header, legend_title, legend_item].

Why it subclasses ``StatisticalSettings``
----------------------------------------
It is the nearest builder with a line-shaped Generate tab, so the shared
helpers are reused. Its own Generate row is written out, because the pie form
is six single-choice controls (Dimension | Metric | Aggregation | Sort |
Palette | Top N -- screenshot ``pie/pie1.png``) rather than the template's
dimension + metrics-list pair, and the service's pie branch reads exactly those
keys.

What this chart deliberately does NOT offer
--------------------------------------------
A pie has no Cartesian axes, so the X-axis and Y-axis label rows are removed
rather than left as controls that cannot change anything. No bars, so "Bar mode"
and "Bar gap" go; no grid either, since none of it applies to a pie trace.
"Show value labels" IS kept -- a pie's slice text is exactly that, and WHAT the
slice text says is the ``pie_textinfo`` dropdown.

The five "Advanced" pie options (pull / rotation / direction / value size /
value colour) become ordinary rows in the Layout tab's right-hand option
column, in the same order the old popover listed them. The old "Advanced" is
not a Qt concept.
"""
from __future__ import annotations
from PySide6.QtWidgets import QWidget, QVBoxLayout, QComboBox, QSpinBox, QCheckBox
from .base import (hint_label, cap_widget, color_swatch, slider_with_readout,
                   page_root, section_box, grid_row, FlowGrid, GEN_W, HINT_GAP)
from .statistical import StatisticalSettings, NONE_SENTINEL

# Old _CONTROL_META option lists for the pie slice text and sweep direction.
PIE_TEXTINFO = ["label", "percent", "value", "label+percent", "label+value"]
PIE_DIRECTION = ["clockwise", "counterclockwise"]

PIE_SORTS = ["Value ↓", "Value ↑", "Category A→Z", "Category Z→A"]
TOP_N_RANGE = (0, 200)

try:
    from services.analysis_service import AGG_FUNCS as _AGG_FUNCS
    AGGS = list(_AGG_FUNCS.keys())
except Exception:  # pragma: no cover - keeps the form buildable standalone
    AGGS = ['Avg', 'Sum', 'Median', 'Count', 'Min', 'Max']



class PieChartSettings(StatisticalSettings):
    """Generate + Layout + Typography settings for the Pie & Donut type."""

    def _build(self):
        """Build the widget."""
        super()._build()
        # The template's x/y/palette shape does not describe this form: the pie
        # takes ONE dimension and ONE optional metric (the runner still receives
        # one-element lists per _WIDGET_SPEC), plus the aggregation / sort / top-N
        # scalars the old pie panel showed and the template has no field for.
        self._pending = {'x': None, 'y': None, 'agg': AGGS[0],
                         'sort': PIE_SORTS[0], 'top_n': 0, 'palette': None}
        for attr in ('_combo_dim', '_combo_metric', '_combo_agg', '_combo_sort',
                     '_combo_palette', '_spin_topn', '_cb_textinfo', '_cb_pdir',
                     '_dh_spin', '_cb_center_total', '_pl_spin', '_pr_spin',
                     '_pvs_spin', '_sw_pvc', '_pie_center_font', '_pie_center_style'):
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
        """Dimension | Metric | Aggregation | Sort | Palette | Top N.

        The same six slots, in the same order, as the old pie panel (screenshot
        ``pie/pie1.png``), flowed across the pane rather than pinned to a fixed
        column count.
        """
        self._build()
        root, rl = page_root()
        rl.addWidget(hint_label(
            'Adjust options below. All selections are live — no submit needed until Generate.'))
        flow = FlowGrid()

        dims = list(self._group_cols or [])
        box, self._combo_dim = self._combo_section(
            'Dimension', 'Column to split the data by',
            dims if dims else [''], dims[0] if dims else '', self._on_dim)
        flow.add_section(box)

        # Metric is optional (the runner falls back to value counts), so it
        # carries a BLANK first entry rather than the literal word "None".
        nums = list(self._num_cols or [])
        box, self._combo_metric = self._combo_section(
            'Metric', 'Value to aggregate (optional)',
            [NONE_SENTINEL] + nums, NONE_SENTINEL, self._on_metric)
        flow.add_section(box)

        box, self._combo_agg = self._combo_section(
            'Aggregation', 'How to combine multiple metric values',
            AGGS, AGGS[0], self._on_agg)
        flow.add_section(box)

        box, self._combo_sort = self._combo_section(
            'Sort', 'Slice order around the pie',
            PIE_SORTS, PIE_SORTS[0], self._on_sort)
        flow.add_section(box)

        self._pending.setdefault('palette', self._layout_opts.get('palette') or 'Auto (Theme)')

        tbox = QWidget()
        tl = QVBoxLayout(tbox)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(HINT_GAP)
        self._spin_topn = QSpinBox()
        cap_widget(self._spin_topn, GEN_W)
        self._spin_topn.setRange(*TOP_N_RANGE)
        self._spin_topn.setValue(0)
        self._spin_topn.valueChanged.connect(self._on_topn)
        tl.addWidget(self._spin_topn)
        tl.addStretch()
        flow.add_section(section_box('Top N', tbox, 'Max slices (0 = show all; > 0 folds rest into Other)'))

        rl.addWidget(flow)
        rl.addStretch()
        self._sync_pending()
        return root

    def _sync_pending(self):
        """Pull every Generate control's value into ``_pending``."""
        try:
            self._on_dim(self._combo_dim.currentText())
            self._on_metric(self._combo_metric.currentText())
            self._on_agg(self._combo_agg.currentText())
            self._on_sort(self._combo_sort.currentText())
            self._sync_pie_generate_controls()
            self._on_topn(int(self._spin_topn.value()))
        except Exception:
            pass

    # -- Generate handlers -------------------------------------------------
    def _on_dim(self, text):
        """Handle the dim event."""
        self._pending['x'] = str(text) if text else None
        self._mark_dirty(emit=True)

    def _on_metric(self, text):
        """Handle the metric event."""
        self._pending['y'] = None if str(text or '') in ('', NONE_SENTINEL) else str(text)
        self._sync_pie_generate_controls()
        self._mark_dirty(emit=True)

    def _on_agg(self, text):
        """Handle the agg event."""
        self._pending['agg'] = str(text)
        self._mark_dirty(emit=True)

    def _on_sort(self, text):
        """Handle the sort event."""
        self._pending['sort'] = str(text)
        self._mark_dirty(emit=True)

    def _on_palette(self, text):
        """Handle the palette event."""
        self._pending['palette'] = str(text)
        self._layout_opts['palette'] = str(text)
        self._sync_layout_palette_widget(str(text))
        self._mark_dirty(emit=True)

    def _on_topn(self, value):
        """Handle the topn event."""
        self._pending['top_n'] = int(value or 0)
        self._mark_dirty(emit=True)

    def collect_values(self):
        """The six Generate values, keyed as the pie service branch expects."""
        p = self._pending
        return {'x': p.get('x'), 'y': p.get('y'), 'agg': p.get('agg', AGGS[0]),
                'sort': p.get('sort', PIE_SORTS[0]),
                'top_n': int(p.get('top_n') or 0), 'palette': p.get('palette')}

    def prefill(self, values):
        """Restore a saved pie config, snapping names to options that exist.

        A chart saved against another dataset can name a column or palette that
        is gone, so each value is checked against the combo's items before it is
        displayed -- otherwise the combo would show item 0 while
        collect_values() still returned the stale name.
        """
        _prev_suppress = getattr(self, '_suppress', False)
        self._suppress = True
        try:
            v = values or {}
            p = self._pending
            for key, dflt in (('x', ''), ('y', ''), ('agg', AGGS[0]),
                              ('sort', PIE_SORTS[0]), ('palette', '')):
                raw_v = v.get(key, dflt)
                if key == 'palette' and isinstance(raw_v, (list, tuple)):
                    try:
                        from modules.charts import PALETTES
                        rl = list(raw_v)
                        raw_v = next((k for k, pv in PALETTES.items() if list(pv) == rl), dflt)
                    except Exception:
                        raw_v = dflt
                p[key] = raw_v if raw_v is not None else dflt
            p['top_n'] = int(v.get('top_n') or 0)
            for attr, key, dflt in (('_combo_dim', 'x', ''), ('_combo_metric', 'y', ''),
                                    ('_combo_agg', 'agg', AGGS[0]),
                                    ('_combo_sort', 'sort', PIE_SORTS[0]),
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
            self._sync_layout_palette_widget(p.get('palette'))
            w = getattr(self, '_spin_topn', None)
            if w is not None:
                try:
                    w.blockSignals(True)
                    w.setValue(p['top_n'])
                    w.blockSignals(False)
                except Exception:
                    pass
        finally:
            self._suppress = _prev_suppress


    def _add_pie_rows(self, root):
        """Append the pie slice options to the shared Layout option column.

        The rows go in the order the old "Advanced" popover listed them, after
        the two rows that were always in the main view (text info, donut).
        """
        self._cb_textinfo = QComboBox()
        cap_widget(self._cb_textinfo, 200)
        self._cb_textinfo.addItems(PIE_TEXTINFO)
        self._cb_textinfo.setCurrentText(
            str(self._layout_opts.get("pie_textinfo", "label+percent")))
        self._cb_textinfo.currentTextChanged.connect(
            lambda t: self._set_layout(pie_textinfo=t))
        self._add_option_row(root, grid_row('Text info', self._cb_textinfo))

        dh = slider_with_readout(0.0, 0.9,
                                 float(self._layout_opts.get("donut_hole", 0.0)),
                                 is_int=False, step=0.05)
        self._dh_spin = dh._as_spin
        try:
            self._dh_spin.valueChanged.connect(
                lambda v: self._set_layout(donut_hole=float(v)))
            self._dh_spin.valueChanged.connect(self._sync_center_total_enabled)
        except Exception:
            pass
        self._add_option_row(root, grid_row('Donut', dh))

        self._cb_center_total = QCheckBox('Show metric summary in center')
        self._cb_center_total.setChecked(
            bool(self._layout_opts.get('donut_center_total', False)))
        self._cb_center_total.setToolTip(
            'Show the aggregated metric summary of the visible pie slices inside the donut hole (follows the chart aggregation).')
        self._cb_center_total.toggled.connect(
            lambda checked: self._set_layout(discrete=True, donut_center_total=bool(checked)))
        self._add_option_row(root, grid_row('Center value', self._cb_center_total))
        self._sync_center_total_enabled()

        # -- The five options that sat behind the old "Advanced" popover -----
        pl = slider_with_readout(0.0, 0.5,
                                 float(self._layout_opts.get("pull_slices", 0.0)),
                                 is_int=False, step=0.01)
        self._pl_spin = pl._as_spin
        try:
            self._pl_spin.valueChanged.connect(
                lambda v: self._set_layout(pull_slices=float(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row('Pull', pl))

        pr = slider_with_readout(0, 360, int(self._layout_opts.get("pie_rotation", 0)))
        self._pr_spin = pr._as_spin
        try:
            self._pr_spin.valueChanged.connect(
                lambda v: self._set_layout(pie_rotation=int(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row('Rotation', pr))

        self._cb_pdir = QComboBox()
        cap_widget(self._cb_pdir, 200)
        self._cb_pdir.addItems(PIE_DIRECTION)
        self._cb_pdir.setCurrentText(
            str(self._layout_opts.get("pie_direction", "clockwise")))
        self._cb_pdir.currentTextChanged.connect(
            lambda t: self._set_layout(pie_direction=t))
        self._add_option_row(root, grid_row('Direction', self._cb_pdir))

        self._sb_center_prec = QSpinBox()
        self._sb_center_prec.setRange(0, 6)
        self._sb_center_prec.setValue(int(self._layout_opts.get("center_total_precision", 2)))
        self._sb_center_prec.setToolTip("Decimal places for the donut center total")
        cap_widget(self._sb_center_prec, 120)
        self._sb_center_prec.valueChanged.connect(
            lambda v: self._set_layout(center_total_precision=int(v)))
        self._add_option_row(root, grid_row('Center decimals', self._sb_center_prec, row_key='center_total_precision'))


    def _sync_pie_generate_controls(self):
        """Enable Aggregation only when a Metric column is selected."""
        cb_agg = getattr(self, '_combo_agg', None)
        if cb_agg is not None:
            try:
                cb_agg.setEnabled(bool(self._pending.get('y')))
            except RuntimeError:
                pass

    def _sync_value_label_controls(self):
        super()._sync_value_label_controls()
        ck = getattr(self, '_ck_vals', None)
        ti = getattr(self, '_cb_textinfo', None)
        if ck is not None and ti is not None:
            try:
                ti.setEnabled(bool(ck.isChecked()))
            except RuntimeError:
                pass

    def _sync_center_total_enabled(self, *_args):
        """Only offer center-total toggle & typography while the chart has a hole."""
        checkbox = getattr(self, '_cb_center_total', None)
        spin = getattr(self, '_dh_spin', None)
        has_hole = False
        if spin is not None:
            try:
                has_hole = float(spin.value()) > 0
            except (TypeError, ValueError, RuntimeError):
                has_hole = False
        if checkbox is not None:
            try:
                checkbox.setEnabled(has_hole)
            except RuntimeError:
                pass
        center_checked = bool(self._layout_opts.get('donut_center_total', False))
        if checkbox is not None:
            try:
                center_checked = bool(checkbox.isChecked())
            except RuntimeError:
                pass
        typo_on = has_hole and center_checked
        for attr in ('_sb_center_prec', '_pie_center_size', '_pie_center_color', '_ck_center_auto', '_pie_center_font', '_pie_center_style'):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.setEnabled(typo_on)
                except RuntimeError:
                    pass

    _mask_number_format = False

    def build_layout(self):
        """The shared Layout tab plus the pie-only rows, minus the bar rows."""
        root = super().build_layout()
        # A pie has no axes and no bars, so those controls are removed rather
        # than left in place doing nothing.
        masked = ("X-axis", "Y-axis", "Bar mode", "Bar gap", "bar_opacity", "Show grid", "Show border")
        if self._mask_number_format:
            masked = masked + ("Units", "Decimals")
        self._mask_rows(root, masked)
        self._add_pie_rows(root)
        self._sync_value_label_controls()
        self._sync_center_total_enabled()
        return root

    def prefill_layout(self, values):
        """Restore layout and synchronize Donut center-total enabled state."""
        super().prefill_layout(values)
        sb = getattr(self, '_sb_center_prec', None)
        if sb is not None:
            try:
                sb.blockSignals(True)
                sb.setValue(int(self._layout_opts.get("center_total_precision", 2)))
                sb.blockSignals(False)
            except Exception:
                pass
        self._sync_center_total_enabled()

    def collect_layout(self):
        """Collect pie layout including donut center precision."""
        opts = super().collect_layout()
        sb = getattr(self, '_sb_center_prec', None)
        if sb is not None:
            try:
                opts["center_total_precision"] = int(sb.value())
            except Exception:
                pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)

    def build_typography(self):
        """Shared Typography tab, minus the rows a pie cannot render.

        ``has_axes=False`` in the old metadata, so there is no axis title or axis
        tick to size -- those four rows go. The legend rows STAY:
        ``has_legend=True``, and a pie is the one chart in this family whose
        legend is genuinely always drawn.
        """
        root = super().build_typography()
        self._mask_rows(root, ("axis_title_size", "axis_title_color", "axis_tick_size", "axis_tick_color"))
        from .base import grid_row, section_label, slider_with_readout
        label = section_label("Slice values")
        # Typography controls live in the first option column. Inserting
        # into page_root's outer layout puts them beside the columns and
        # can target a zero-count layout after Qt reparents the column widget.
        column = next((child for child in root.findChildren(QWidget)
                       if child.property('option_column') is True), None)
        layout = column.layout() if column is not None else None
        if layout is None:
            return root
        # -- Slice (data-value) typography: the other half of the issue --
        # Size + colour for the labels drawn ON the slices, kept separate
        # from the donut centre total below. Bound to the typography keys
        # the renderer already prefers (slice_value_size/slice_value_color).
        slice_size = slider_with_readout(8, 28, int(self._typo_opts.get(
            "slice_value_size", 11)))
        self._slice_size = slice_size._as_spin
        self._slice_size.valueChanged.connect(
            lambda value: self._set_typo(slice_value_size=int(value)))
        slice_color_row, self._ck_sliceauto, self._sw_slicecol = (
            self._auto_color_control('slice_value_color', 'Slice color', label_w=120))
        center_size = slider_with_readout(8, 28, int(self._typo_opts.get(
            "pie_center_total_size", self._layout_opts.get("pie_value_size", 12))))
        self._pie_center_size = center_size._as_spin
        self._pie_center_size.valueChanged.connect(
            lambda value: self._set_typo(pie_center_total_size=int(value)))
        center_color_row, self._ck_center_auto, self._pie_center_color = (
            self._auto_color_control('pie_center_total_color', 'Donut total color', label_w=120))
        from .statistical import FSTYLES, _fonts
        fonts = _fonts()
        center_font = QComboBox()
        cap_widget(center_font, 220)
        center_font.addItems(fonts)
        want_cf = str(self._typo_opts.get(
            "pie_center_total_family", self._typo_opts.get("family", "Inter")
        ))
        if want_cf not in fonts and fonts:
            want_cf = fonts[0]
        center_font.setCurrentText(want_cf)
        center_font.currentTextChanged.connect(
            lambda t: self._set_typo(discrete=True, pie_center_total_family=t)
        )
        self._pie_center_font = center_font

        center_style = QComboBox()
        cap_widget(center_style, 220)
        center_style.addItems(FSTYLES)
        want_cs = str(self._typo_opts.get("pie_center_total_style", "Bold"))
        if want_cs not in FSTYLES:
            want_cs = "Bold" if "Bold" in FSTYLES else FSTYLES[0]
        center_style.setCurrentText(want_cs)
        center_style.currentTextChanged.connect(
            lambda t: self._set_typo(discrete=True, pie_center_total_style=t)
        )
        self._pie_center_style = center_style

        insert_at = layout.count()
        if insert_at > 0 and layout.itemAt(insert_at - 1).spacerItem() is not None:
            insert_at -= 1
        for widget in (
            label,
            grid_row("Slice size", slice_size, 120),
            slice_color_row,
            grid_row("Donut total size", center_size, 120),
            center_color_row,
            grid_row("Donut total font", center_font, 120),
            grid_row("Donut total style", center_style, 120),
        ):
            layout.insertWidget(insert_at, widget)
            insert_at += 1
        self._sync_center_total_enabled()
        return root

    def prefill_typography(self, values):
        """Perform prefill typography."""
        super().prefill_typography(values)
        values = dict(values or {})
        slice_size = getattr(self, "_slice_size", None)
        if slice_size is not None:
            try:
                slice_size.blockSignals(True)
                slice_size.setValue(int(values.get("slice_value_size", 11)))
                slice_size.blockSignals(False)
            except RuntimeError:
                pass
        slice_auto = getattr(self, "_ck_sliceauto", None)
        slice_swatch = getattr(self, "_sw_slicecol", None)
        if slice_auto is not None and slice_swatch is not None:
            current = str(values.get("slice_value_color", "auto"))
            is_auto = current.lower() == "auto"
            try:
                slice_auto.blockSignals(True)
                slice_auto.setChecked(is_auto)
                slice_auto.blockSignals(False)
                slice_swatch.setEnabled(not is_auto)
                if hasattr(slice_swatch, "_retint"):
                    slice_swatch._retint('#111827' if is_auto else current)
            except RuntimeError:
                pass
        size = getattr(self, "_pie_center_size", None)
        if size is not None:
            try:
                size.blockSignals(True)
                size.setValue(int(values.get("pie_center_total_size",
                                             self._layout_opts.get("pie_value_size", 12))))
                size.blockSignals(False)
            except RuntimeError:
                pass
        swatch = getattr(self, "_pie_center_color", None)
        if swatch is not None and hasattr(swatch, "_retint"):
            try:
                swatch._retint(str(values.get("pie_center_total_color",
                                              self._layout_opts.get("pie_value_color", "auto"))))
            except RuntimeError:
                pass
        cfont = getattr(self, "_pie_center_font", None)
        if cfont is not None:
            try:
                want_cf = str(values.get("pie_center_total_family", values.get("family", "Inter")))
                cfont.blockSignals(True)
                if cfont.findText(want_cf) >= 0:
                    cfont.setCurrentText(want_cf)
                cfont.blockSignals(False)
            except RuntimeError:
                pass
        cstyle = getattr(self, "_pie_center_style", None)
        if cstyle is not None:
            try:
                want_cs = str(values.get("pie_center_total_style", "Bold"))
                cstyle.blockSignals(True)
                if cstyle.findText(want_cs) >= 0:
                    cstyle.setCurrentText(want_cs)
                cstyle.blockSignals(False)
            except RuntimeError:
                pass

    def collect_typography(self):
        """Collect typography."""
        opts = super().collect_typography()
        slice_size = getattr(self, "_slice_size", None)
        if slice_size is not None:
            try:
                opts["slice_value_size"] = int(slice_size.value())
            except RuntimeError:
                pass
        slice_auto = getattr(self, "_ck_sliceauto", None)
        slice_swatch = getattr(self, "_sw_slicecol", None)
        if slice_auto is not None and slice_swatch is not None:
            try:
                if slice_auto.isChecked():
                    opts["slice_value_color"] = "auto"
                else:
                    val = getattr(slice_swatch, "_color_value", None) or slice_swatch.text()
                    opts["slice_value_color"] = str(val or "#111827")
            except RuntimeError:
                pass
        size = getattr(self, "_pie_center_size", None)
        if size is not None:
            try:
                opts["pie_center_total_size"] = int(size.value())
            except RuntimeError:
                pass
        swatch = getattr(self, "_pie_center_color", None)
        if swatch is not None:
            opts["pie_center_total_color"] = str(getattr(swatch, "_color_value", "auto"))
        cfont = getattr(self, "_pie_center_font", None)
        if cfont is not None:
            try:
                opts["pie_center_total_family"] = str(cfont.currentText() or "Inter")
            except RuntimeError:
                pass
        cstyle = getattr(self, "_pie_center_style", None)
        if cstyle is not None:
            try:
                opts["pie_center_total_style"] = str(cstyle.currentText() or "Bold")
            except RuntimeError:
                pass
        return opts

