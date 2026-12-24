"""Statistical chart settings -- the reference template for every other analysis type."""
from __future__ import annotations
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QComboBox, QLineEdit, QCheckBox, QPushButton, QLabel, QSizePolicy, QSpinBox
from .base import (AnalysisSettingsBase, section_label, hint_label, cap_widget, multi_select_combo, slider_with_readout, exp_slider_with_readout, color_swatch, live_preview_label, apply_preview_font, legend_position_row, legend_orientation_row, colorbar_position_row, COMPACT_W, GEN_W, PAGE_MARGINS, PAGE_SPACING, ROW_SPACING, HINT_GAP, SECTION_GAP, page_root, section_box, grid_row, FlowGrid)
from desktop.theme import group_label_style
NONE_SENTINEL = ''
# The "no grouping" entry renders as a blank field, not the literal word
# "None". "None" read like an actual selectable value sitting in the combo,
# and the backend already treats both '' and 'None' as "no grouping"
# (see analysis_service._single_choice_value), so a blank is unambiguous.
# The hint under the field carries the meaning instead.
# The picker offers every family the app bundles (chart_display.available_fonts
# resolves the bundled set plus any fontconfig-visible extras, once and cached).
# Every offered name renders in Qt previews, on the chart, and in exports --
# no missing-family silent fallbacks.
# (The wish-list that used to live here was superseded by available_fonts().)


def _fonts() -> list:
    """Picker choices: everything the app bundles first, then anything
    fontconfig-visible on this machine."""
    try:
        from chart_display import available_fonts
        return [f["family"] for f in available_fonts(prefer=['Inter'])]
    except Exception:
        try:
            from font_bundle import bundled_families
            fams = bundled_families()
            if fams:
                return fams
        except Exception:
            pass
        return ['DejaVu Sans', 'DejaVu Serif', 'DejaVu Sans Mono']


FSTYLES = ['Normal', 'Bold', 'Italic', 'Bold Italic']
LPOS = ['outside', 'inside', 'auto']
BMODES = ['group', 'stack', 'overlay']
# The legend placement choices are NOT listed here: they are read from the
# backend by ``legend_position_row`` (see ``.base``) so the UI can never offer a
# position the renderer does not understand. A second local list is exactly how
# a control ends up offering a value that silently renders as the default.
# Header alignment. Lower-case keys are what chart_display stores; the
# friendly labels are what the combo shows. Kept in the same style as the
# other option lists above.
HALIGNS = ['left', 'center', 'right']
HALIGN_LABELS = {'left': 'Left', 'center': 'Center', 'right': 'Right'}
NUMBER_UNITS = ['Auto', 'Plain', 'Thousands (K)', 'Millions (M)', 'Billions (B)', 'Trillions (T)']
NUMBER_UNIT_KEYS = {'auto': 'auto', 'plain': 'none', 'thousands (k)': 'thousands',
                    'millions (m)': 'millions', 'billions (b)': 'billions',
                    'trillions (t)': 'trillions'}
NUMBER_UNIT_LABELS = {NUMBER_UNIT_KEYS[lbl.lower()]: lbl for lbl in NUMBER_UNITS}
NUMBER_DECIMALS = (-1, 6)
NUMBER_DECIMALS_AUTO = -1

def _number_unit_label(stored) -> str:
    """Perform number unit label."""
    key = str(stored or 'auto').strip().lower()
    if key in NUMBER_UNIT_LABELS:
        return NUMBER_UNIT_LABELS[key]
    for label in NUMBER_UNITS:
        if label.strip().lower() == key:
            return label
    return NUMBER_UNITS[0]

class StatisticalSettings(AnalysisSettingsBase):
    """Generate + Layout + Typography settings for the statistical type."""
    def _build(self):
        """Build the widget."""
        try:
            from chart_display import default_layout_opts, default_typo_opts
            self._layout_opts = default_layout_opts()
            self._typo_opts = default_typo_opts()
        except Exception:
            self._layout_opts = {}
            self._typo_opts = {}
        self._pending = {'x': None, 'y': [], 'palette': None}
        for attr in ('_as_slider', '_as_spin', '_axs_slider', '_axs_spin', '_cb_bmode', '_cb_fam', '_cb_fstyle', '_cb_halign', '_cb_hfont', '_cb_hfstyle', '_cb_legclick', '_cb_legorder', '_cb_legorient', '_cb_legpos', '_cb_lpos', '_ck_border', '_ck_grid', '_ck_vals', '_combo_groupby', '_combo_metrics', '_combo_palette', '_gap_slider', '_gap_spin', '_bop_spin', '_hs_slider', '_hs_spin', '_le_leg', '_le_title', '_le_x', '_le_y', '_ls_slider', '_ls_spin', '_prev1', '_prev2', '_sw_acol', '_sw_hcol', '_sw_lcol', '_sw_tcol', '_ts_slider', '_ts_spin', '_tips_spin', '_sw_tipcol', '_ck_tipauto', '_cb_layout_palette', '_cb_num_units', '_sb_decimals'):
            if not hasattr(self, attr):
                setattr(self, attr, None)
    def prefill(self, values):
        """Perform prefill."""
        self._suppress = True
        try:
            v = values or {}
            try:
                self._pending['x'] = v.get('x', '')
                self._pending['y'] = list(v.get('y', []) or [])
                self._pending['palette'] = v.get('palette', None)
            except Exception:
                pass
            try:
                if getattr(self, '_combo_groupby', None) is not None:
                    opts = [NONE_SENTINEL] + list(self._group_cols or [])
                    want = self._pending.get('x') or NONE_SENTINEL
                    idx = opts.index(want) if want in opts else 0
                    self._combo_groupby.setCurrentIndex(idx)
            except Exception:
                pass
            try:
                if getattr(self, '_combo_metrics', None) is not None:
                    self._combo_metrics.set_selection(list(self._pending.get('y') or []))
            except Exception:
                pass
            try:
                if getattr(self, '_combo_palette', None) is not None:
                    self._combo_palette.blockSignals(True)
                    pal = str(self._pending.get('palette') or '')
                    if pal and pal in [self._combo_palette.itemText(i) for i in range(self._combo_palette.count())]:
                        self._combo_palette.setCurrentText(pal)
                    elif self._combo_palette.count() > 0:
                        self._combo_palette.setCurrentIndex(0)
                    self._combo_palette.blockSignals(False)
            except Exception:
                pass
            self._sync_layout_palette_widget(self._pending.get('palette'))
        finally:
            self._suppress = False
    def prefill_layout(self, values):
        """Perform prefill layout."""
        self._suppress = True
        try:
            try:
                from chart_display import default_layout_opts
                base = default_layout_opts()
            except Exception:
                base = {}
            base.update(values or {})
            self._layout_opts = base
            for attr, key in (("_le_title", "title"), ("_le_x", "x_label"), ("_le_y", "y_label"),
                              ("_le_y2", "y2_label"), ("_le_leg", "legend_title"),
                              ("_le_cb", "colorbar_title"), ("_le_cb_title", "colorbar_title")):
                try:
                    w = getattr(self, attr, None)
                    if w is not None:
                        w.blockSignals(True)
                        w.setText(str(self._layout_opts.get(key, "") or ""))
                        w.blockSignals(False)
                except Exception:
                    pass
            for attr, key in (("_ck_vals", "show_value_labels"), ("_ck_grid", "show_grid"),
                              ("_ck_border", "show_border"), ("_ck_markers", "show_markers"),
                              ("_ck_ann", "heatmap_show_text"), ("_ck_annot", "heatmap_show_text"),
                              ("_cb_center_total", "donut_center_total")):
                try:
                    w = getattr(self, attr, None)
                    if w is not None:
                        w.blockSignals(True)
                        w.setChecked(bool(self._layout_opts.get(key, False)))
                        w.blockSignals(False)
                except Exception:
                    pass
            for attr, key, dflt in (("_cb_lpos", "label_position", "outside"),
                                    ("_cb_bmode", "bar_mode", "group"),
                                    ("_cb_legpos", "legend_position", "Top Right"),
                                    ("_cb_legorient", "legend_orientation", "Auto"),
                                    ("_cb_legorder", "legend_order", "Normal"),
                                    ("_cb_legclick", "legend_itemclick", "toggle"),
                                    ("_cb_textinfo", "pie_textinfo", "label+percent"),
                                    ("_cb_pdir", "pie_direction", "clockwise"),
                                    ("_cb_lshape", "line_shape", "linear"),
                                    ("_cb_lfill", "line_fill", "none"),
                                    ("_cb_cbpos", "colorbar_position", "right"),
                                    ("_cb_cb_pos", "colorbar_position", "right"),
                                    ("_cb_cborient", "colorbar_orientation", "auto"),
                                    ("_cb_cb_orient", "colorbar_orientation", "auto"),
                                    ("_cb_cs", "heatmap_colorscale", "RdBu"),
                                    ("_cb_rmode", "render_mode", "svg"),
                                    ("_cb_ialign", "table_index_align", "left"),
                                    ("_cb_dalign", "table_data_align", "right"),
                                    ("_cb_numfmt", "table_number_format", ",.2f"),
                                    ("_cb_basemap", "map_basemap", "monochrome"),
                                    ("_cb_proj", "map_projection", "natural earth")):
                try:
                    w = getattr(self, attr, None)
                    if w is None:
                        continue
                    w.blockSignals(True)
                    want = str(self._layout_opts.get(key, dflt) or dflt)
                    friendly = {"toggle": "Toggle item",
                                "toggleothers": "Toggle others",
                                "false": "Do nothing",
                                "none": "Do nothing"}
                    if key == "legend_itemclick":
                        want = friendly.get(want, "")
                        if want not in [w.itemText(i) for i in range(w.count())]:
                            want = friendly[dflt]
                            self._layout_opts[key] = dflt
                    else:
                        if key == "render_mode" and want.strip().lower() == "webgl":
                            want = "canvas"
                            self._layout_opts[key] = "canvas"
                        items = [w.itemText(i) for i in range(w.count())]
                        if want not in items:
                            ci = next((t for t in items if t.lower() == want.lower()), None)
                            want = ci if ci is not None else dflt
                            self._layout_opts[key] = want
                    w.setCurrentText(want)
                    w.blockSignals(False)
                except Exception:
                    pass
            for attr, key, dflt in (("_gap_spin", "bar_gap", 0.28),
                                    ("_lw_spin", "line_width", 2),
                                    ("_bins_spin", "histogram_bins", 30),
                                    ("_op_spin", "histogram_opacity", 0.8),
                                    ("_bop_spin", "bar_opacity", 0.75),
                                    ("_dh_spin", "donut_hole", 0.0),
                                    ("_spin_donut", "donut_hole", 0.0),
                                    ("_pl_spin", "pull_slices", 0.0),
                                    ("_spin_pull", "pull_slices", 0.0),
                                    ("_pr_spin", "pie_rotation", 0),
                                    ("_spin_rot", "pie_rotation", 0),
                                    ("_pvs_spin", "pie_value_size", 11),
                                    ("_spin_pval", "pie_value_size", 11),
                                    ("_ms_spin", "marker_size", 6),
                                    ("_spin_msize", "marker_size", 6),
                                    ("_spin_ssize", "marker_size", 6),
                                    ("_mo_spin", "marker_opacity", 0.8),
                                    ("_spin_sopacity", "marker_opacity", 0.8),
                                    ("_cbtsz_spin", "colorbar_title_size", 11),
                                    ("_spin_cbtitle_sz", "colorbar_title_size", 11),
                                    ("_cbts_spin", "colorbar_tick_size", 10),
                                    ("_spin_cbtick_sz", "colorbar_tick_size", 10),
                                    ("_prec_spin", "heatmap_annotation_precision", 2),
                                    ("_spin_annot_prec", "heatmap_annotation_precision", 2),
                                    ("_ann_spin", "heatmap_annotation_size", 10),
                                    ("_spin_annot_sz", "heatmap_annotation_size", 10),
                                    ("_thh_spin", "table_header_height", 28),
                                    ("_rqh_spin", "table_header_height", 28)):
                try:
                    w = getattr(self, attr, None)
                    if w is not None:
                        w.blockSignals(True)
                        val = self._layout_opts.get(key, dflt)
                        coerced = float(val if val is not None else dflt) if isinstance(dflt, float) else int(val if val is not None else dflt)
                        w.setValue(coerced)
                        if hasattr(w, "_sync_slider"):
                            w._sync_slider(coerced)
                        w.blockSignals(False)
                except Exception:
                    pass
            for attr, key in (("_sw_pvc", "pie_value_color"), ("_sw_pcol", "pie_value_color"),
                              ("_sw_cbtclr", "colorbar_title_color"), ("_sw_cbtitle_col", "colorbar_title_color"),
                              ("_sw_cbtc", "colorbar_tick_color"), ("_sw_cbtick_col", "colorbar_tick_color"),
                              ("_sw_ann", "heatmap_annotation_color"), ("_sw_annot_col", "heatmap_annotation_color")):
                try:
                    w = getattr(self, attr, None)
                    if w is not None and hasattr(w, "_retint"):
                        val = str(self._layout_opts.get(key, "auto") or "auto")
                        w._retint(val)
                except Exception:
                    pass
            self._sync_layout_palette_widget(self._layout_opts.get("palette") or self._pending.get("palette"))
            self._prefill_number_format(self._layout_opts.get("number_format"))
        finally:
            self._suppress = False
    def _halign_key(self, label):
        """'Center' -> 'center'; anything unrecognised falls back to 'left'."""
        text = str(label or '').strip().lower()
        return text if text in HALIGNS else 'left'

    def prefill_typography(self, values):
        """Perform prefill typography."""
        self._suppress = True
        try:
            try:
                from chart_display import default_typo_opts
                base = default_typo_opts()
            except Exception:
                base = {}
            base.update(values or {})
            self._typo_opts = base
            for attr, key in (("_cb_fam", "family"), ("_cb_fstyle", "font_style"), ("_cb_hfont", "header_family"), ("_cb_hfstyle", "header_font_style")):
                try:
                    w = getattr(self, attr, None)
                    if w is not None:
                        w.blockSignals(True)
                        w.setCurrentText(str(self._typo_opts.get(key, "")))
                        w.blockSignals(False)
                except Exception:
                    pass
            for attr, key, dflt in (("_hs_spin", "header_size", 28), ("_ts_spin", "axis_title_size", 16), ("_axs_spin", "axis_tick_size", 12), ("_ls_spin", "legend_item_size", 11), ("_tips_spin", "tooltip_size", 12)):
                try:
                    w = getattr(self, attr, None)
                    if w is not None:
                        w.blockSignals(True)
                        w.setValue(int(self._typo_opts.get(key, dflt)))
                        w.blockSignals(False)
                except Exception:
                    pass
            try:
                w = getattr(self, "_cb_halign", None)
                if w is not None:
                    _a = self._halign_key(self._typo_opts.get("header_align", "left"))
                    w.blockSignals(True)
                    w.setCurrentText(HALIGN_LABELS[_a])
                    w.blockSignals(False)
            except Exception:
                pass
            try:
                from desktop.theme import current_mode
                mode = current_mode()
            except Exception:
                mode = "light"
            auto_ink = "#f8fafc" if mode == "dark" else "#111827"
            for attr, key in (("_sw_hcol", "header_color"), ("_sw_tcol", "axis_title_color"), ("_sw_acol", "axis_tick_color"), ("_sw_lcol", "legend_item_color"), ("_sw_tipcol", "tooltip_color")):
                try:
                    w = getattr(self, attr, None)
                    if w is not None and hasattr(w, "_retint"):
                        value = str(self._typo_opts.get(key, ""))
                        w._retint("auto" if value.lower() in ("", "auto", "none") else value)
                except Exception:
                    pass
            for attr, key in (("_ck_tipauto", "tooltip_color"),):
                try:
                    check = getattr(self, attr, None)
                    if check is not None:
                        check.blockSignals(True)
                        check.setChecked(str(self._typo_opts.get(key, "auto")).lower() == "auto")
                        check.blockSignals(False)
                        swatch = getattr(self, "_sw_tipcol", None)
                        if swatch is not None:
                            swatch.setEnabled(not check.isChecked())
                except Exception:
                    pass
            try:
                self._refresh_previews()
            except Exception:
                pass
            try:
                self.refresh_tooltip_fields()
            except Exception:
                pass
        except Exception:
            pass
        finally:
            self._suppress = False

    def set_tooltip_model(self, chart_model):
        """Attach the latest rendered chart model and refresh dynamic tooltip inputs."""
        self._tooltip_chart_model = chart_model if isinstance(chart_model, dict) else None
        self.refresh_tooltip_fields()

    def refresh_tooltip_fields(self, chart_model=None):
        """Sync dynamic Tooltip text QLineEdit rows without breaking typing focus."""
        if chart_model is not None:
            self._tooltip_chart_model = chart_model if isinstance(chart_model, dict) else None
        lay = getattr(self, "_tooltip_fields_lay", None)
        if lay is None:
            return
        try:
            from chart_display import extract_tooltip_fields
        except Exception:
            return
        try:
            cfg = self.collect_values() if hasattr(self, "collect_values") else dict(getattr(self, "_pending", {}) or {})
        except Exception:
            cfg = dict(getattr(self, "_pending", {}) or {})
        fields = extract_tooltip_fields(getattr(self, "_tooltip_chart_model", None), cfg)
        existing_map = self._typo_opts.get("tooltip_labels")
        if not isinstance(existing_map, dict):
            existing_map = {}

        field_sig = [(s["key"], s["role"], s["default"]) for s in fields]
        edits = getattr(self, "_tooltip_field_edits", None) or {}
        if (
            field_sig == getattr(self, "_tooltip_fields_sig", None)
            and len(edits) == len(fields)
            and all(s["key"] in edits for s in fields)
        ):
            # Reuse existing QLineEdit widgets in-place so typing cursor & focus are never lost
            for spec in fields:
                fkey = spec["key"]
                ed = edits.get(fkey)
                if ed is None or ed.hasFocus():
                    continue
                cur_val = str(existing_map.get(fkey, "") or "")
                if ed.text() != cur_val:
                    ed.blockSignals(True)
                    ed.setText(cur_val)
                    ed.blockSignals(False)
            return

        # Clear old dynamic rows cleanly only when the chart's field list actually changed
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._tooltip_field_edits = {}
        self._tooltip_fields_sig = field_sig

        lw = int(getattr(self, "_tooltip_field_label_w", 96) or 96)
        for spec in fields:
            fkey = spec["key"]
            role = spec["role"]
            dflt = spec["default"]
            cur_val = str(existing_map.get(fkey, "") or "")
            ed = QLineEdit(cur_val)
            ed.setPlaceholderText(f"Auto ({dflt})")
            ed.setToolTip(
                f"Legend & tooltip label for {role}: {fkey}\n"
                f"Applies to both hover tooltips and aggregated series legends.\n"
                f"Leave blank to display '{dflt}'."
            )
            ed.textChanged.connect(lambda txt, k=fkey: self._on_tooltip_field_edited(k, txt))
            ed.editingFinished.connect(self._flush_tooltip_label_edit)
            self._tooltip_field_edits[fkey] = ed
            lay.addWidget(grid_row(role, ed, lw))

    def _on_tooltip_field_edited(self, field_key: str, text: str):
        """Buffer tooltip label edits and debounce chart reload so typing never freezes."""
        cur = dict(self._typo_opts.get("tooltip_labels") or {}) if isinstance(self._typo_opts.get("tooltip_labels"), dict) else {}
        val = str(text or "")
        if val.strip():
            cur[field_key] = val
        else:
            cur.pop(field_key, None)
        self._typo_opts["tooltip_labels"] = cur
        self._dirty = True
        if getattr(self, "_suppress", False):
            return
        timer = getattr(self, "_tooltip_emit_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._flush_tooltip_label_edit)
            self._tooltip_emit_timer = timer
        timer.start(450)

    def _flush_tooltip_label_edit(self):
        """Emit the buffered tooltip_labels change once typing pauses or finishes."""
        timer = getattr(self, "_tooltip_emit_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        if getattr(self, "_suppress", False):
            return
        cur = dict(self._typo_opts.get("tooltip_labels") or {}) if isinstance(self._typo_opts.get("tooltip_labels"), dict) else {}
        self._set_typo(tooltip_labels=cur)
    def _on_groupby(self, text):
        """Handle the groupby event."""
        self._pending['x'] = None if text in ('', NONE_SENTINEL) else text
        # emit=True so the host panel learns the form is dirty (Re-Generate
        # stays disabled until something actually changed).
        self._mark_dirty(emit=True)
    def _on_metrics(self, sel):
        """Handle the metrics event."""
        self._pending['y'] = list(sel or [])
        self._mark_dirty(emit=True)
    def _on_palette(self, text):
        """Handle the palette event."""
        self._pending['palette'] = text
        self._layout_opts['palette'] = text
        self._sync_layout_palette_widget(text)
        self._mark_dirty(emit=True)
    def _sync_layout_palette_widget(self, pal):
        """Synchronize layout palette widget."""
        w = getattr(self, '_cb_layout_palette', None)
        if w is None:
            return
        try:
            w.blockSignals(True)
            want = str(pal or '').strip()
            items = [w.itemText(i) for i in range(w.count())]
            if want and want in items:
                w.setCurrentText(want)
            elif items:
                w.setCurrentIndex(0)
            w.blockSignals(False)
        except Exception:
            pass
    def _sync_value_label_controls(self):
        """Enable Label pos only when Show value labels is checked."""
        ck = getattr(self, '_ck_vals', None)
        cb = getattr(self, '_cb_lpos', None)
        if ck is not None and cb is not None:
            try:
                cb.setEnabled(bool(ck.isChecked()))
            except RuntimeError:
                pass

    def _on_bar_mode_changed(self, text: str):
        self._set_layout(bar_mode=text)
        sp = getattr(self, '_bop_spin', None)
        if sp is not None:
            try:
                sp.setEnabled(str(text or '').strip().lower() == 'overlay')
            except RuntimeError:
                pass

    def _on_show_value_labels_toggled(self, v: bool):
        self._set_layout(show_value_labels=bool(v))
        self._sync_value_label_controls()

    def _on_layout_palette(self, text):
        """Handle the layout palette event."""
        self._pending['palette'] = text
        gc = getattr(self, '_combo_palette', None)
        if gc is not None:
            try:
                gc.blockSignals(True)
                if str(text) in [gc.itemText(i) for i in range(gc.count())]:
                    gc.setCurrentText(str(text))
                gc.blockSignals(False)
            except Exception:
                pass
        self._set_layout(discrete=True, palette=str(text))
    def _build_palette_row(self):
        """Build palette row (with Auto (Theme) Light/Dark default)."""
        raw_pals = [str(p) for p in (getattr(self, '_palette_names', None) or []) if str(p).strip()]
        pals = ['Auto (Theme)'] + [p for p in raw_pals if p != 'Auto (Theme)']
        self._cb_layout_palette = QComboBox()
        cap_widget(self._cb_layout_palette, 200)
        self._cb_layout_palette.addItems(pals)
        from desktop.widgets.analysis_settings.base import apply_palette_swatches
        apply_palette_swatches(self._cb_layout_palette)
        cur = str(self._layout_opts.get('palette') or self._pending.get('palette') or 'Auto (Theme)')
        if cur in pals:
            self._cb_layout_palette.setCurrentText(cur)
        self._cb_layout_palette.setToolTip('Auto (Theme) syncs with Light/Dark mode; pick a palette to override live')
        self._cb_layout_palette.currentTextChanged.connect(self._on_layout_palette)
        return grid_row('Color palette', self._cb_layout_palette, row_key='palette')
    def _build_number_format_rows(self):
        """Build number format rows."""
        fmt = dict(self._layout_opts.get('number_format') or {})
        self._cb_num_units = QComboBox()
        cap_widget(self._cb_num_units, 160)
        self._cb_num_units.addItems(NUMBER_UNITS)
        self._cb_num_units.setCurrentText(_number_unit_label(fmt.get('units')))
        self._cb_num_units.setToolTip('K/M/B/T scaling for numeric values (axis ticks, labels, table cells, and tooltips)')
        self._cb_num_units.currentTextChanged.connect(lambda t: self._set_number_format(units=t))
        self._sb_decimals = QSpinBox()
        cap_widget(self._sb_decimals, 160)
        self._sb_decimals.setRange(NUMBER_DECIMALS[0], NUMBER_DECIMALS[1])
        raw_dec = fmt.get('decimals')
        self._sb_decimals.setValue(NUMBER_DECIMALS_AUTO if raw_dec in (None, '', 'auto') else int(raw_dec))
        self._sb_decimals.setSpecialValueText('Auto')
        self._sb_decimals.setToolTip('Decimal places shown on value labels and hover tooltips (Auto keeps short form)')
        self._sb_decimals.valueChanged.connect(lambda v: self._set_number_format(decimals=v))
        return grid_row('Units', self._cb_num_units, row_key='number_units'), grid_row('Decimals', self._sb_decimals, row_key='number_decimals')
    def _prefill_number_format(self, raw_fmt):
        """Perform prefill number format."""
        fmt = dict(raw_fmt or {}) if isinstance(raw_fmt, dict) else {}
        try:
            u = getattr(self, '_cb_num_units', None)
            if u is not None:
                u.blockSignals(True)
                u.setCurrentText(_number_unit_label(fmt.get('units')))
                u.blockSignals(False)
        except Exception:
            pass
        try:
            d = getattr(self, '_sb_decimals', None)
            if d is not None:
                raw = fmt.get('decimals')
                d.blockSignals(True)
                d.setValue(NUMBER_DECIMALS_AUTO if raw in (None, '', 'auto') else int(raw))
                d.blockSignals(False)
        except Exception:
            pass
    def _collect_number_format(self):
        """Collect number format."""
        units = getattr(self, '_cb_num_units', None)
        decimals = getattr(self, '_sb_decimals', None)
        try:
            if units is None or decimals is None:
                return None
            place = int(decimals.value())
            label = str(units.currentText() or NUMBER_UNITS[0])
            return {'units': NUMBER_UNIT_KEYS.get(label.strip().lower(), 'auto'),
                    'decimals': 'auto' if place == NUMBER_DECIMALS_AUTO else place}
        except Exception:
            return None
    def _set_number_format(self, **kw):
        """Set number format."""
        current = dict(self._layout_opts.get('number_format') or {})
        if 'units' in kw and kw['units'] is not None:
            u = str(kw['units']).strip().lower()
            current['units'] = NUMBER_UNIT_KEYS.get(u, u if u in {'auto', 'none', 'thousands', 'millions', 'billions', 'trillions'} else 'auto')
        if 'decimals' in kw and kw['decimals'] is not None:
            d = kw['decimals']
            current['decimals'] = 'auto' if (d in ('', 'auto') or int(d) == NUMBER_DECIMALS_AUTO) else int(d)
        self._set_layout(discrete=True, number_format=current)
    def collect_values(self):
        """Collect values."""
        try:
            x = self._pending.get('x')
            y = list(self._pending.get('y') or [])
            pal = self._pending.get('palette')
        except Exception:
            x, y, pal = None, [], None
        return {'x': x, 'y': y, 'palette': pal}
    def build_generate(self):
        """Build generate."""
        self._build()
        root, rl = page_root()
        rl.addWidget(hint_label('Adjust options below. All selections are live \u2014 no submit needed until Generate.'))
        # Sections flow across the pane (see FlowGrid): as many per line as
        # fit, each line stretched to the pane's full width, the remainder on
        # the next line at the left. A fixed three-per-row grid instead left
        # the right-hand side of the tab empty and made the page taller than
        # the pane it sits in.
        flow = FlowGrid()
        gbody = QWidget()
        gl = QVBoxLayout(gbody)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(HINT_GAP)
        self._combo_groupby = QComboBox()
        cap_widget(self._combo_groupby, GEN_W)
        opts = [NONE_SENTINEL] + list(self._group_cols or [])
        self._combo_groupby.addItems(opts)
        cur = self._pending.get('x')
        idx = opts.index(cur) if cur in opts else 0
        self._combo_groupby.setCurrentIndex(idx if idx >= 0 else 0)
        if not self._pending.get('x'):
            self._pending['x'] = None if self._combo_groupby.currentIndex() <= 0 else self._combo_groupby.currentText()
        self._combo_groupby.currentTextChanged.connect(self._on_groupby)
        gl.addWidget(self._combo_groupby)
        gl.addStretch()
        flow.add_section(section_box('Group by (optional)', gbody, 'Leave blank to summarise the whole dataset'))
        mbody = QWidget()
        ml = QVBoxLayout(mbody)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(HINT_GAP)
        self._combo_metrics = multi_select_combo(list(self._num_cols or []))
        cap_widget(self._combo_metrics, GEN_W)
        try:
            self._combo_metrics.set_selection(list(self._pending.get('y') or []))
        except Exception:
            pass
        try:
            self._combo_metrics.selection_changed.connect(self._on_metrics)
        except Exception:
            pass
        ml.addWidget(self._combo_metrics)
        ml.addStretch()
        flow.add_section(section_box('Metrics', mbody, 'One or more numeric columns'))
        self._pending.setdefault('palette', self._layout_opts.get('palette') or 'Auto (Theme)')
        rl.addWidget(flow)
        rl.addStretch()
        return root
    @staticmethod
    def _check_row(box, row_key=None):
        """A checkbox that carries its own label (design: the tick box sits
        in the label column instead of getting a separate leading label)."""
        row = QWidget()
        if row_key:
            row.setProperty('row_key', str(row_key))
        hl = QHBoxLayout(row)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(ROW_SPACING)
        hl.addWidget(box)
        hl.addStretch()
        return row
    @staticmethod
    def _option_column():
        """A vertical stack of option rows.

        The Layout/Typography tabs lay several of these side by side (as in
        chart_designs.pdf) so every control stays visible inside the short
        top pane of the analysis splitter instead of clipping/scrolling.

        The ``option_column`` property is how a builder that inherits this page
        finds the column again in order to append its own type-specific rows to
        it (see ``AnalysisSettingsBase._add_option_row``).
        """
        col = QWidget()
        col.setProperty('option_column', True)
        lay = QVBoxLayout(col)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(HINT_GAP)
        return col, lay
    def build_layout(self):
        """Build layout."""
        root, rl = page_root()
        cols = QWidget()
        cl = QHBoxLayout(cols)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(SECTION_GAP)
        left, ll_ = self._option_column()
        right, rr = self._option_column()
        rl.addWidget(hint_label('\u2728 Live Preview \u2014 changes appear instantly on the chart \u2192'))
        # -- Left column: chart / axis / legend titles (chart_designs.pdf) --
        self._le_title = QLineEdit(str(self._layout_opts.get('title', '') or ''))
        self._le_title.setPlaceholderText('Statistics of <metric> by <group>')
        self._le_title.textChanged.connect(lambda t: self._set_layout(title=t))
        ll_.addWidget(grid_row('Chart title', self._le_title, row_key='title'))
        self._le_x = QLineEdit(str(self._layout_opts.get('x_label', '') or ''))
        self._le_x.textChanged.connect(lambda t: self._set_layout(x_label=t))
        ll_.addWidget(grid_row('X-axis', self._le_x, row_key='x_label'))
        self._le_y = QLineEdit(str(self._layout_opts.get('y_label', '') or ''))
        self._le_y.textChanged.connect(lambda t: self._set_layout(y_label=t))
        ll_.addWidget(grid_row('Y-axis', self._le_y, row_key='y_label'))
        self._le_leg = QLineEdit(str(self._layout_opts.get('legend_title', '') or ''))
        self._le_leg.textChanged.connect(lambda t: self._set_layout(legend_title=t))
        ll_.addWidget(grid_row('Legend title', self._le_leg, row_key='legend_title'))
        # The mockup's Layout tab lists no legend-position row; it stays with
        # the other legend control (still exercised) rather than being dropped.
        # All eight placements are offered, plus the direction the items run in
        # and the order they appear -- a Top/Bottom band is only legible when
        # the row is horizontal, and a reversed order is what makes a stacked
        # band read top-down instead of bottom-up.
        _leg_row, self._cb_legpos = legend_position_row(self._layout_opts,
                                                        self._set_layout)
        (_lo_row, self._cb_legorient, self._cb_legorder, self._cb_legclick,
         _click_row) = legend_orientation_row(self._layout_opts,
                                              self._set_layout)
        ll_.addWidget(_leg_row)
        ll_.addWidget(_lo_row)
        ll_.addWidget(_click_row)
        ll_.addWidget(self._build_palette_row())
        ll_.addStretch()
        # -- Right column: the design's display rows, in design order --------
        self._ck_vals = QCheckBox('Show value labels')
        self._ck_vals.setChecked(bool(self._layout_opts.get('show_value_labels', True)))
        self._ck_vals.toggled.connect(self._on_show_value_labels_toggled)
        rr.addWidget(self._check_row(self._ck_vals, row_key='show_value_labels'))
        self._cb_lpos = QComboBox()
        cap_widget(self._cb_lpos, 200)
        self._cb_lpos.addItems(LPOS)
        self._cb_lpos.setCurrentText(str(self._layout_opts.get('label_position', 'outside')))
        self._cb_lpos.currentTextChanged.connect(lambda t: self._set_layout(label_position=t))
        rr.addWidget(grid_row('Label position', self._cb_lpos, row_key='label_position'))
        self._sync_value_label_controls()
        self._cb_bmode = QComboBox()
        cap_widget(self._cb_bmode, 200)
        self._cb_bmode.addItems(BMODES)
        self._cb_bmode.setCurrentText(str(self._layout_opts.get('bar_mode', 'group')))
        self._cb_bmode.currentTextChanged.connect(self._on_bar_mode_changed)
        rr.addWidget(grid_row('Bar mode', self._cb_bmode, row_key='bar_mode'))
        bop = slider_with_readout(0.2, 1.0, float(self._layout_opts.get('bar_opacity', 0.75)), is_int=False, step=0.05)
        self._bop_spin = bop._as_spin
        self._bop_spin.valueChanged.connect(lambda v: self._set_layout(bar_opacity=float(v)))
        rr.addWidget(grid_row('Bar opacity', bop, row_key='bar_opacity'))
        self._bop_spin.setEnabled(str(self._cb_bmode.currentText()).lower() == 'overlay')
        gap = exp_slider_with_readout(0.9, float(self._layout_opts.get('bar_gap', 0.28)), k=2.0)
        self._gap_slider = gap._as_slider
        self._gap_spin = gap._as_spin
        try:
            self._gap_spin.valueChanged.connect(lambda v: self._set_layout(bar_gap=float(v)))
        except Exception:
            pass
        rr.addWidget(grid_row('Bar gap', gap, row_key='bar_gap'))
        _u_row, _d_row = self._build_number_format_rows()
        rr.addWidget(_u_row)
        rr.addWidget(_d_row)
        self._ck_grid = QCheckBox('Show grid')
        self._ck_grid.setChecked(bool(self._layout_opts.get('show_grid', True)))
        self._ck_grid.toggled.connect(lambda v: self._set_layout(show_grid=bool(v)))
        rr.addWidget(self._check_row(self._ck_grid, row_key='show_grid'))
        # Sits directly under "Show grid" (design order) and controls every
        # frame the chart draws around a key: the legend plate and the colour
        # bar / colour range.  Checked by default -- that is the look the
        # charts already had, so this is a control over the existing border,
        # not a new decoration.
        self._ck_border = QCheckBox('Show border')
        self._ck_border.setChecked(bool(self._layout_opts.get('show_border', False)))
        self._ck_border.setToolTip(
            'Border around the legend, colour bar / colour range')
        self._ck_border.toggled.connect(lambda v: self._set_layout(show_border=bool(v)))
        rr.addWidget(self._check_row(self._ck_border, row_key='show_border'))
        rr.addStretch()
        cl.addWidget(left, stretch=1)
        cl.addWidget(right, stretch=1)
        rl.addWidget(cols)
        rl.addStretch()
        return root
    def _set_layout(self, emit=True, discrete=False, **kw):
        """Set layout."""
        try:
            self._layout_opts.update(kw)
        except Exception:
            pass
        self._dirty = True
        if emit and not getattr(self, "_suppress", False):
            try:
                payload = {'layout': dict(self._layout_opts)}
                if discrete:
                    payload['discrete'] = True
                self.values_changed.emit(payload)
            except Exception:
                pass
    def build_typography(self):
        """Build typography."""
        root, rl = page_root()
        cols = QWidget()
        cl = QHBoxLayout(cols)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(SECTION_GAP)
        # Narrow label column: these three stacks sit side by side, so the
        # controls need the horizontal room (chart_designs.pdf).
        label_w = 120
        body, bl = self._option_column()
        head, hl = self._option_column()
        axis, al = self._option_column()
        rl.addWidget(hint_label('\u2728 Live Preview \u2014 changes appear instantly on the chart \u2192'))
        # -- Column 1: body font (family / style) + its live preview --------
        self._cb_fam = QComboBox()
        cap_widget(self._cb_fam, 220)
        fonts = _fonts()
        self._cb_fam.addItems(fonts)
        # Inter is the documented default but is not installed everywhere; if it
        # is missing, setCurrentText() silently leaves the combo on item 0 while
        # _typo_opts still says "Inter", so the chart would keep asking for a
        # font that does not exist. Snap the stored value to what is listed.
        want = str(self._typo_opts.get('family', 'Inter'))
        if want not in fonts and fonts:
            want = fonts[0]
            self._typo_opts['family'] = want
        self._cb_fam.setCurrentText(want)
        self._cb_fam.currentTextChanged.connect(lambda t: self._set_typo(discrete=True, family=t))
        bl.addWidget(grid_row('Font family', self._cb_fam, label_w, row_key='family'))
        self._cb_fstyle = QComboBox()
        cap_widget(self._cb_fstyle, 220)
        self._cb_fstyle.addItems(FSTYLES)
        self._cb_fstyle.setCurrentText(str(self._typo_opts.get('font_style', 'Normal')))
        self._cb_fstyle.currentTextChanged.connect(lambda t: self._set_typo(discrete=True, font_style=t))
        bl.addWidget(grid_row('Font style', self._cb_fstyle, label_w, row_key='font_style'))
        self._prev1 = live_preview_label()
        bl.addWidget(self._prev1)
        bl.addStretch()
        # -- Column 2: the header (the chart title) + its live preview ------
        hs = slider_with_readout(10, 60, int(self._typo_opts.get('header_size', 28)))
        self._hs_slider = hs._as_slider
        self._hs_spin = hs._as_spin
        try:
            self._hs_spin.valueChanged.connect(lambda v: self._set_typo(header_size=int(v)))
        except Exception:
            pass
        hl.addWidget(grid_row('Chart title size', hs, label_w, row_key='header_size'))
        self._sw_hcol = color_swatch(str(self._typo_opts.get('header_color', 'auto')), lambda c: self._set_typo(header_color=c))
        hl.addWidget(grid_row('Chart title color', self._sw_hcol, label_w, row_key='header_color'))
        self._cb_hfont = QComboBox()
        cap_widget(self._cb_hfont, 220)
        self._cb_hfont.addItems(fonts)
        want_h = str(self._typo_opts.get('header_family', 'Inter'))
        if want_h not in fonts and fonts:
            want_h = fonts[0]
            self._typo_opts['header_family'] = want_h
        self._cb_hfont.setCurrentText(want_h)
        self._cb_hfont.currentTextChanged.connect(lambda t: self._set_typo(discrete=True, header_family=t))
        hl.addWidget(grid_row('Chart title font', self._cb_hfont, label_w, row_key='header_family'))
        self._cb_hfstyle = QComboBox()
        cap_widget(self._cb_hfstyle, 220)
        self._cb_hfstyle.addItems(FSTYLES)
        self._cb_hfstyle.setCurrentText(str(self._typo_opts.get('header_font_style', 'Normal')))
        self._cb_hfstyle.currentTextChanged.connect(lambda t: self._set_typo(discrete=True, header_font_style=t))
        hl.addWidget(grid_row('Chart title style', self._cb_hfstyle, label_w, row_key='header_font_style'))
        # Header alignment. Sits with the other header controls because it is
        # a property of the header; the canvas-wide anchors in
        # chart_display make it auto-adjust to the card width and cover the
        # legend column as well as the plot.
        self._cb_halign = QComboBox()
        cap_widget(self._cb_halign, 220)
        self._cb_halign.addItems([HALIGN_LABELS[a] for a in HALIGNS])
        _cur_halign = str(self._typo_opts.get('header_align', 'left') or 'left').strip().lower()
        if _cur_halign not in HALIGNS:
            _cur_halign = 'left'
        self._cb_halign.setCurrentText(HALIGN_LABELS[_cur_halign])
        self._cb_halign.currentTextChanged.connect(
            lambda lbl: self._set_typo(
                header_align=self._halign_key(lbl)))
        hl.addWidget(grid_row('Chart title align', self._cb_halign, label_w, row_key='header_align'))
        self._prev2 = live_preview_label()
        hl.addWidget(self._prev2)
        hl.addStretch()
        # -- Column 3: axis + legend typography -----------------------------
        ts = slider_with_readout(8, 32, int(self._typo_opts.get('axis_title_size', 16)))
        self._ts_slider = ts._as_slider
        self._ts_spin = ts._as_spin
        try:
            self._ts_spin.valueChanged.connect(lambda v: self._set_typo(axis_title_size=int(v)))
        except Exception:
            pass
        al.addWidget(grid_row('Axis title size', ts, label_w, row_key='axis_title_size'))
        self._sw_tcol = color_swatch(str(self._typo_opts.get('axis_title_color', 'auto')), lambda c: self._set_typo(axis_title_color=c))
        al.addWidget(grid_row('Axis title color', self._sw_tcol, label_w, row_key='axis_title_color'))
        axs = slider_with_readout(8, 24, int(self._typo_opts.get('axis_tick_size', 12)))
        self._axs_slider = axs._as_slider
        self._axs_spin = axs._as_spin
        try:
            self._axs_spin.valueChanged.connect(lambda v: self._set_typo(axis_tick_size=int(v)))
        except Exception:
            pass
        al.addWidget(grid_row('Axis tick size', axs, label_w, row_key='axis_tick_size'))
        self._sw_acol = color_swatch(str(self._typo_opts.get('axis_tick_color', 'auto')), lambda c: self._set_typo(axis_tick_color=c))
        al.addWidget(grid_row('Axis tick color', self._sw_acol, label_w, row_key='axis_tick_color'))
        ls = slider_with_readout(8, 24, int(self._typo_opts.get('legend_item_size', 11)))
        self._ls_slider = ls._as_slider
        self._ls_spin = ls._as_spin
        try:
            self._ls_spin.valueChanged.connect(lambda v: self._set_typo(legend_item_size=int(v), legend_title_size=int(v)))
        except Exception:
            pass
        al.addWidget(grid_row('Legend size', ls, label_w, row_key='legend_item_size'))
        self._sw_lcol = color_swatch(str(self._typo_opts.get('legend_item_color', 'auto')), lambda c: self._set_typo(legend_item_color=c, legend_title_color=c))
        al.addWidget(grid_row('Legend color', self._sw_lcol, label_w, row_key='legend_item_color'))
        tooltip_size = slider_with_readout(8, 32, int(self._typo_opts.get('tooltip_size', 12)))
        self._tips_spin = tooltip_size._as_spin
        self._tips_spin.valueChanged.connect(lambda v: self._set_typo(tooltip_size=int(v)))
        al.addWidget(grid_row('Tooltip size', tooltip_size, label_w, row_key='tooltip_size'))
        tooltip_color_row, self._ck_tipauto, self._sw_tipcol = self._auto_color_control(
            'tooltip_color', 'Tooltip color', label_w)
        al.addWidget(tooltip_color_row)
        tip_hdr = section_label('Legend & tooltip labels')
        tip_hdr.setToolTip(
            "Custom labels for each field shown in legends and hover tooltips. "
            "Leave any box blank to use the auto-cleaned column name."
        )
        al.addWidget(tip_hdr)
        self._tooltip_fields_host = QWidget()
        self._tooltip_fields_lay = QVBoxLayout(self._tooltip_fields_host)
        self._tooltip_fields_lay.setContentsMargins(0, 0, 0, 0)
        self._tooltip_fields_lay.setSpacing(6)
        self._tooltip_field_edits = {}
        self._tooltip_field_label_w = label_w
        al.addWidget(self._tooltip_fields_host)
        self.refresh_tooltip_fields()
        al.addStretch()
        cl.addWidget(body, stretch=1)
        cl.addWidget(head, stretch=1)
        cl.addWidget(axis, stretch=1)
        rl.addWidget(cols)
        rl.addStretch()
        self._refresh_previews()
        return root
    def _auto_color_control(self, key, label, label_w=120):
        """Color picker with a theme-aware automatic-contrast default.

        Built as one compact widget and handed to ``grid_row`` -- exactly how
        every other typography control is built -- so the Auto tick and the
        swatch sit hard against the caption on the same left edge as the
        Font style and other column controls, instead of a bespoke row
        whose spacing drifted away from the rest of the page.
        """
        # Compact group: keep Auto and the swatch immediately together and
        # push any spare horizontal space to the trailing side of the row.
        group = QWidget()
        # Maximum: the Auto+swatch group may never take leftover width -- it
        # stays packed against the caption and the trailing stretch owns the
        # rest of the row.
        group.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        group_lay = QHBoxLayout(group)
        group_lay.setContentsMargins(0, 0, 0, 0)
        group_lay.setSpacing(4)
        auto = QCheckBox('Auto')
        auto.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        auto.setToolTip('Choose a readable color automatically for the current chart theme')
        current = str(self._typo_opts.get(key, 'auto'))
        is_auto = current.lower() == 'auto'
        swatch = color_swatch('#111827' if is_auto else current,
                              lambda color: self._set_typo(**{key: color}))
        swatch.setEnabled(not is_auto)
        auto.setChecked(is_auto)
        auto.toggled.connect(lambda checked: (swatch.setEnabled(not checked),
            self._set_typo(**{key: 'auto' if checked else str(swatch.text() or '#111827')})))
        group_lay.addWidget(auto)
        group_lay.addWidget(swatch)
        return grid_row(label, group, label_w, row_key=key), auto, swatch
    def _set_typo(self, emit=True, discrete=False, **kw):
        """Update typography options and (optionally) notify listeners.

        ``discrete`` marks a one-shot choice from a combo box rather than a
        value being dragged: the page uses it to pick a much shorter live
        preview debounce, since a single deliberate pick should not wait out
        the slider delay.
        """
        no_emit = kw.pop('_no_emit', False) if isinstance(kw, dict) else False
        try:
            self._typo_opts.update(kw)
        except Exception:
            pass
        # Same dirty-gate contract as _set_layout.
        self._dirty = True
        try:
            self._refresh_previews()
        except Exception:
            pass
        if emit and not no_emit and not getattr(self, "_suppress", False):
            try:
                self.values_changed.emit({'typography': dict(self._typo_opts),
                                          'discrete': bool(discrete)})
            except Exception:
                pass
    def _refresh_previews(self):
        """Refresh previews."""
        try:
            if getattr(self, '_prev1', None) is not None:
                apply_preview_font(self._prev1, str(self._typo_opts.get('family', 'Inter')), str(self._typo_opts.get('font_style', 'Normal')))
        except Exception:
            pass
        try:
            if getattr(self, '_prev2', None) is not None:
                apply_preview_font(self._prev2, str(self._typo_opts.get('header_family', 'Inter')), str(self._typo_opts.get('header_font_style', 'Normal')), int(self._typo_opts.get('header_size', 28)))
        except Exception:
            pass

    def collect_layout(self):
        """Collect layout."""
        opts = dict(self._layout_opts)
        for attr, key in (("_le_title", "title"), ("_le_x", "x_label"), ("_le_y", "y_label"),
                          ("_le_y2", "y2_label"), ("_le_leg", "legend_title"),
                          ("_le_cb", "colorbar_title"), ("_le_cb_title", "colorbar_title")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    opts[key] = str(w.text() or "").strip()
                except Exception:
                    pass
        for attr, key in (("_ck_vals", "show_value_labels"), ("_ck_grid", "show_grid"),
                          ("_ck_border", "show_border"), ("_ck_markers", "show_markers"),
                          ("_ck_ann", "heatmap_show_text"), ("_ck_annot", "heatmap_show_text"),
                          ("_cb_center_total", "donut_center_total")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    opts[key] = bool(w.isChecked())
                except Exception:
                    pass
        for attr, key in (("_cb_lpos", "label_position"), ("_cb_bmode", "bar_mode"),
                          ("_cb_legpos", "legend_position"), ("_cb_legorient", "legend_orientation"),
                          ("_cb_legorder", "legend_order"), ("_cb_textinfo", "pie_textinfo"),
                          ("_cb_pdir", "pie_direction"), ("_cb_lshape", "line_shape"),
                          ("_cb_lfill", "line_fill"), ("_cb_cbpos", "colorbar_position"),
                          ("_cb_cb_pos", "colorbar_position"), ("_cb_cborient", "colorbar_orientation"),
                          ("_cb_cb_orient", "colorbar_orientation"), ("_cb_cs", "heatmap_colorscale"),
                          ("_cb_rmode", "render_mode"), ("_cb_ialign", "table_index_align"),
                          ("_cb_dalign", "table_data_align"), ("_cb_numfmt", "table_number_format"),
                          ("_cb_basemap", "map_basemap"), ("_cb_proj", "map_projection")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    opts[key] = str(w.currentText() or "").strip()
                except Exception:
                    pass
        w = getattr(self, "_cb_legclick", None)
        if w is not None:
            try:
                txt = str(w.currentText() or "").lower()
                opts["legend_itemclick"] = "toggleothers" if "others" in txt else ("false" if "nothing" in txt or "false" in txt or "none" in txt else "toggle")
            except Exception:
                pass
        for attr, key in (("_gap_spin", "bar_gap"), ("_lw_spin", "line_width"),
                          ("_bins_spin", "histogram_bins"), ("_op_spin", "histogram_opacity"), ("_bop_spin", "bar_opacity"),
                          ("_dh_spin", "donut_hole"), ("_spin_donut", "donut_hole"),
                          ("_pl_spin", "pull_slices"), ("_spin_pull", "pull_slices"),
                          ("_pr_spin", "pie_rotation"), ("_spin_rot", "pie_rotation"),
                          ("_pvs_spin", "pie_value_size"), ("_spin_pval", "pie_value_size"),
                          ("_ms_spin", "marker_size"), ("_spin_msize", "marker_size"),
                          ("_spin_ssize", "marker_size"), ("_mo_spin", "marker_opacity"),
                          ("_spin_sopacity", "marker_opacity"),
                          ("_cbtsz_spin", "colorbar_title_size"), ("_spin_cbtitle_sz", "colorbar_title_size"),
                          ("_cbts_spin", "colorbar_tick_size"), ("_spin_cbtick_sz", "colorbar_tick_size"),
                          ("_prec_spin", "heatmap_annotation_precision"), ("_spin_annot_prec", "heatmap_annotation_precision"),
                          ("_ann_spin", "heatmap_annotation_size"), ("_spin_annot_sz", "heatmap_annotation_size"),
                          ("_thh_spin", "table_header_height"), ("_rqh_spin", "table_header_height")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    opts[key] = w.value()
                except Exception:
                    pass
        for attr, key in (("_sw_pvc", "pie_value_color"), ("_sw_pcol", "pie_value_color"),
                          ("_sw_cbtclr", "colorbar_title_color"), ("_sw_cbtitle_col", "colorbar_title_color"),
                          ("_sw_cbtc", "colorbar_tick_color"), ("_sw_cbtick_col", "colorbar_tick_color"),
                          ("_sw_ann", "heatmap_annotation_color"), ("_sw_annot_col", "heatmap_annotation_color")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    val = str(getattr(w, "_color_value", w.text()) or "").strip()
                    opts[key] = "auto" if val.lower() in ("", "auto", "none") else val
                except Exception:
                    pass
        pw = getattr(self, "_cb_layout_palette", None)
        if pw is not None:
            try:
                pv = str(pw.currentText() or "").strip()
                if pv:
                    opts["palette"] = pv
            except Exception:
                pass
        nfmt = self._collect_number_format()
        if nfmt:
            opts["number_format"] = nfmt
        self._layout_opts.update(opts)
        return dict(self._layout_opts)

    def collect_typography(self):
        """Collect typography."""
        opts = dict(self._typo_opts)
        for attr, key in (("_cb_fam", "family"), ("_cb_fstyle", "font_style"),
                          ("_cb_hfont", "header_family"), ("_cb_hfstyle", "header_font_style")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    opts[key] = str(w.currentText() or "").strip()
                except Exception:
                    pass
        w = getattr(self, "_cb_halign", None)
        if w is not None:
            try:
                opts["header_align"] = self._halign_key(w.currentText())
            except Exception:
                pass
        for attr, key in (("_hs_spin", "header_size"), ("_ts_spin", "axis_title_size"),
                          ("_axs_spin", "axis_tick_size"), ("_ls_spin", "legend_item_size"),
                          ("_tips_spin", "tooltip_size")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    opts[key] = int(w.value())
                except Exception:
                    pass
        for attr, key in (("_sw_hcol", "header_color"), ("_sw_tcol", "axis_title_color"),
                          ("_sw_acol", "axis_tick_color"), ("_sw_lcol", "legend_item_color")):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    val = str(getattr(w, "_color_value", w.text()) or "").strip()
                    opts[key] = "auto" if val.lower() in ("", "auto", "none") else val
                except Exception:
                    pass
        for ck_attr, sw_attr, key in (("_ck_tipauto", "_sw_tipcol", "tooltip_color"),):
            ck = getattr(self, ck_attr, None)
            sw = getattr(self, sw_attr, None)
            if ck is not None and sw is not None:
                try:
                    if ck.isChecked():
                        opts[key] = "auto"
                    else:
                        val = str(getattr(sw, "_color_value", sw.text()) or "").strip()
                        opts[key] = "auto" if val.lower() in ("", "auto", "none") else val
                except Exception:
                    pass
        edits = getattr(self, "_tooltip_field_edits", None)
        if isinstance(edits, dict) and edits:
            tmap = dict(opts.get("tooltip_labels") or {}) if isinstance(opts.get("tooltip_labels"), dict) else {}
            for fkey, w_ed in edits.items():
                try:
                    val = str(w_ed.text() or "")
                    if val.strip():
                        tmap[fkey] = val
                    else:
                        tmap.pop(fkey, None)
                except Exception:
                    pass
            opts["tooltip_labels"] = tmap
        self._typo_opts.update(opts)
        return dict(self._typo_opts)
