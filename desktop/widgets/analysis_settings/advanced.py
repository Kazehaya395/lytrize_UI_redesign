"""Generate and display controls for the new ECharts visual families."""
from __future__ import annotations

from PySide6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QLineEdit, QSpinBox, QWidget, QVBoxLayout

from .base import FlowGrid, GEN_W, HINT_GAP, SECTION_GAP, cap_widget, color_swatch, grid_row, hint_label, multi_select_combo, page_root, section_box
from .categorical import CategoricalSettings
from .correlation import COLORSCALES_ALL
from .pie_chart import PieChartSettings

ADV_AGGS = ["Sum", "Avg", "Median", "Count", "Min", "Max", "Distinct Count", "Row count"]
_DFLT_PALS = ["Default Blue-Purple", "Vibrant", "Ocean", "Sunset", "Earth", "Pastel", "Colorblind Safe"]


class AdvancedChartSettings(CategoricalSettings):
    family = ""

    def __init__(self, parent=None):
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._extra_fields = {}
        self._extra_layout_fields = {}
        self._extra_layout_defaults = {}

    def _palette_choices(self):
        """Perform palette choices."""
        pals = [str(p) for p in (getattr(self, "_palette_names", None) or []) if str(p).strip()]
        if not pals:
            try:
                from modules.charts import PALETTES
                if PALETTES:
                    pals = list(PALETTES.keys())
            except Exception:
                pass
        pals = pals or list(_DFLT_PALS)
        return ['Auto (Theme)'] + [p for p in pals if p != 'Auto (Theme)']

    def _choices(self):
        """Perform choices."""
        dims = list(self._group_cols or [])
        all_cols = list(self._all_cols or dims)
        nums = list(self._num_cols or [])
        pals = self._palette_choices()
        if self.family == "sankey":
            return [("source_col", dims, dims[0] if dims else ""),
                    ("target_col", dims, dims[1] if len(dims) > 1 else ""),
                    ("stage3_col", ["None"] + dims, "None"),
                    ("stage4_col", ["None"] + dims, "None"),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("entity_col", ["None"] + all_cols, "None"),
                    ("top_n", ["30", "60", "120", "250", "All"], "120")]
        if self.family == "sunburst":
            return [("path_cols", dims, dims[:3]),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("entity_col", ["None"] + all_cols, "None"),
                    ("null_policy", ["exclude", "unknown"], "exclude"),
                    ("top_n", ["10", "15", "25", "50", "All"], "15")]
        if self.family == "calendar_heatmap":
            dt = list(self._dt_cols or [])
            dates = dt + [c for c in dims if c not in dt]
            return [("date_col", dates, dates[0] if dates else ""),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("missing_policy", ["blank", "zero"], "blank"),
                    ("color_scale_mode", ["minmax", "robust"], "minmax")]
        if self.family == "globe_extruded_map":
            return [("location_col", dims, dims[0] if dims else ""),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count")]
        if self.family == "waterfall":
            return [("x", dims, dims[0] if dims else ""),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("order_mode", ["source", "order_col", "category_asc", "value_desc", "value_asc"], "source"),
                    ("order_col", ["None"] + all_cols, "None"),
                    ("step_type_col", ["None"] + dims, "None"),
                    ("breakdown_col", ["None"] + dims, "None"),
                    ("top_n", ["25", "60", "120", "All"], "60")]
        if self.family == "funnel":
            return [("x", dims, dims[0] if dims else ""),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("order_mode", ["source", "order_col", "value_desc", "value_asc"], "source"),
                    ("order_col", ["None"] + all_cols, "None"),
                    ("entity_col", ["None"] + all_cols, "None"),
                    ("segment_col", ["None"] + dims, "None"),
                    ("top_n", ["20", "60", "120", "All"], "60")]
        if self.family == "radial_gauge":
            return [("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Avg"),
                    ("target_mode", ["None", "Manual number", "Column aggregation"], "None"),
                    ("target_value", "__line_edit__", ""),
                    ("target_col", ["None", "Row count"] + all_cols, "None"),
                    ("target_agg", ADV_AGGS, "Avg")]
        return []

    def _build_advanced_generate(self):
        """Build a compact FlowGrid with only family-specific fields for
        advanced chart types (sankey, sunburst, calendar_heatmap,
        waterfall, funnel, globe, extruded map).

        Uses the same page_root/hint/stretch shell as the categorical and
        statistical templates so this tab matches their margins, spacing and
        section geometry exactly -- the advanced forms used to carry their own
        bare layout, which rendered wider and cramped against the pane edge.
        """
        from .base import page_root
        root, rl = page_root()
        rl.addWidget(hint_label('Pick the columns below. Charts are live -- Generate re-renders with the current selection.'))
        flow = FlowGrid()
        labels = {
            'source_col': ('Source column', 'Where the flow starts'),
            'target_col': ('Target column', 'Where the flow goes'),
            'stage3_col': ('Stage 3 column', 'Optional 3rd flow stage'),
            'stage4_col': ('Stage 4 column', 'Optional 4th flow stage'),
            'value_col': ('Value column', 'Flow or step metric (or Row count)'),
            'agg': ('Aggregation', 'Sum, Avg, Median, Count, or Distinct'),
            'entity_col': ('Entity ID (Distinct)', 'ID column for Distinct Count'),
            'path_cols': ('Hierarchy columns', 'Outer-most to inner-most rings'),
            'null_policy': ('Null path handling', 'Exclude or group as Unknown'),
            'top_n': ('Max items / cap', 'Limit items kept per level'),
            'date_col': ('Date column', 'Calendar date column'),
            'missing_policy': ('Missing days', 'Leave blank or zero-fill days'),
            'color_scale_mode': ('Color scale range', 'Full Min-Max or Robust P5-P95'),
            'location_col': ('Location column', 'Column holding place names'),
            'x': ('Category / Stage', 'Steps or stages in sequence'),
            'order_mode': ('Step / stage order', 'Keep source order or sort'),
            'order_col': ('Order column', 'Column defining step sequence'),
            'step_type_col': ('Step type column', 'Start, Delta, Subtotal, or Total'),
            'breakdown_col': ('Driver column', 'Tooltip contributor breakdown'),
            'segment_col': ('Segment column', 'Split stage tooltip by segment'),
            'target_mode': ('Target source', 'None, manual number, or column aggregation'),
            'target_value': ('Manual target value', 'Numeric benchmark (when Target source = Manual number)'),
            'target_col': ('Target column', 'Any column to aggregate as goal / benchmark'),
            'target_agg': ('Target aggregation', 'Aggregation for Target column (Sum, Avg, Count, …)'),
            'palette': ('Color palette', 'Palette for chart elements'),
            'heatmap_colorscale': ('Color scale', 'Continuous day intensity ramp'),
        }
        for key, choices, default in self._choices():
            want = self._pending.get(key, default)
            if key == "path_cols":
                widget = multi_select_combo(choices)
                sel = [c for c in (want if isinstance(want, (list, tuple)) else [want]) if c in choices]
                widget.set_selection(sel or default)
                widget.selection_changed.connect(lambda selected, k=key: self._on_extra(k, selected))
                selected_val = widget.current_selected()
            elif choices == "__line_edit__":
                widget = QLineEdit()
                widget.setPlaceholderText("e.g. 85 or 100000")
                widget.setText("" if want in (None, "") else str(want))
                widget.textChanged.connect(lambda text, k=key: self._on_extra(k, text))
                selected_val = widget.text()
            else:
                widget = QComboBox()
                str_choices = [str(item) for item in choices] or [""]
                widget.addItems(str_choices)
                if key == "palette":
                    from desktop.widgets.analysis_settings.base import apply_palette_swatches
                    apply_palette_swatches(widget)
                matched = next((c for c in str_choices if c.lower() == str(want).strip().lower()), None)
                if matched is not None:
                    widget.setCurrentText(matched)
                elif str(default) in str_choices:
                    widget.setCurrentText(str(default))
                widget.currentTextChanged.connect(lambda selected, k=key: self._on_extra(k, selected))
                selected_val = widget.currentText()
            cap_widget(widget, GEN_W)
            self._extra_fields[key] = widget
            body = QWidget()
            lay = QVBoxLayout(body)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(HINT_GAP)
            lay.addWidget(widget)
            lay.addStretch()
            title, hint = labels.get(key, (key.replace("_", " ").title(), 'Choose field for this visual'))
            flow.add_section(section_box(title, body, hint))
            self._pending[key] = selected_val
        rl.addWidget(flow)
        rl.addStretch()
        self._sync_radial_target_controls()
        return root

    def _sync_advanced_generate_controls(self):
        """Enable entity_col only for Distinct Count and order_col only for order_mode=='order_col'."""
        agg = str(self._pending.get("agg") or "").strip().lower()
        w_ent = self._extra_fields.get("entity_col")
        if w_ent is not None:
            try:
                w_ent.setEnabled(agg == "distinct count")
            except RuntimeError:
                pass
        om = str(self._pending.get("order_mode") or "").strip().lower()
        w_ord = self._extra_fields.get("order_col")
        if w_ord is not None:
            try:
                w_ord.setEnabled(om == "order_col")
            except RuntimeError:
                pass

    def _sync_radial_target_controls(self):
        """Enable only the active Radial Gauge target controls matching Target source."""
        self._sync_advanced_generate_controls()
        if self.family != "radial_gauge":
            return
        mode = str(self._pending.get("target_mode") or "None").strip().lower()
        w_val = self._extra_fields.get("target_value")
        w_col = self._extra_fields.get("target_col")
        w_agg = self._extra_fields.get("target_agg")
        try:
            if w_val is not None:
                w_val.setEnabled(mode == "manual number")
            if w_col is not None:
                w_col.setEnabled(mode == "column aggregation")
            if w_agg is not None:
                w_agg.setEnabled(mode == "column aggregation")
        except RuntimeError:
            pass

    def build_generate(self):
        # These families have a different semantic field set from a
        # categorical bar. Building the inherited eight-field form and hiding
        # it leaves stale controls in the object tree and makes collect/prefill
        # disagree with what the user sees.
        """Build generate."""
        self._build()
        self._extra_fields = {}
        root = self._build_advanced_generate()
        return root

    def _on_extra(self, key, value):
        """Handle the extra event."""
        self._pending[key] = list(value) if key == "path_cols" else value
        if key in {"agg", "order_mode", "target_mode"}:
            self._sync_radial_target_controls()
        if key in {"palette", "heatmap_colorscale"}:
            self._layout_opts[key] = self._pending[key]
            lw = self._extra_layout_fields.get(key)
            if lw is not None:
                try:
                    lw.blockSignals(True)
                    lw.setCurrentText(str(self._pending[key]))
                    lw.blockSignals(False)
                except Exception:
                    try:
                        lw.blockSignals(False)
                    except Exception:
                        pass
            if key == "palette" and self.family == "waterfall":
                try:
                    from modules.charts import COLORS, PALETTES
                    pal_cols = list(PALETTES.get(str(self._pending[key]), COLORS))
                    dflts = {"increase_color": "#10b981", "decrease_color": "#ef4444", "total_color": "#6366f1"}
                    is_default = (pal_cols == list(COLORS))
                    mapped = (dflts if is_default or len(pal_cols) < 3 else {
                        "increase_color": pal_cols[0],
                        "decrease_color": pal_cols[1],
                        "total_color": pal_cols[2],
                    })
                    for sk, sv in mapped.items():
                        self._layout_opts[sk] = sv
                        sw = self._extra_layout_fields.get(sk)
                        if sw is not None and hasattr(sw, "_retint"):
                            sw._retint(sv)
                except Exception:
                    pass
        if key == "target_mode":
            self._sync_radial_target_controls()
        self._mark_dirty(emit=True)

    def collect_values(self):
        """Collect values."""
        values = {}
        for key in ("source_col", "target_col", "target_mode", "target_value", "target_agg",
                    "stage3_col", "stage4_col",
                    "value_col", "agg", "entity_col", "null_policy",
                    "missing_policy", "color_scale_mode", "order_mode",
                    "order_col", "step_type_col", "breakdown_col",
                    "segment_col", "top_n", "path_cols", "date_col",
                    "location_col", "x", "palette", "heatmap_colorscale"):
            if key in self._pending:
                value = self._pending[key]
                values[key] = (None if value in ("", "Row count") and key == "x"
                               else value)
        return values

    def prefill(self, values):
        """Perform prefill."""
        _prev_suppress = getattr(self, '_suppress', False)
        self._suppress = True
        try:
            super().prefill(values)
            values = dict(values or {})
            defaults_by_key = {k: dflt for k, _choices, dflt in self._choices()}
            for key, widget in self._extra_fields.items():
                selected = values.get(key)
                if key == "palette" and isinstance(selected, (list, tuple)):
                    try:
                        from modules.charts import PALETTES
                        sel_list = list(selected)
                        selected = next((k for k, v in PALETTES.items() if list(v) == sel_list), None)
                    except Exception:
                        selected = None
                try:
                    if widget is None:
                        continue
                    widget.blockSignals(True)
                    if key == "path_cols":
                        widget.set_selection(list(selected or []))
                        self._pending[key] = widget.current_selected()
                    elif isinstance(widget, QLineEdit):
                        widget.setText("" if selected is None else str(selected))
                        self._pending[key] = widget.text()
                    else:
                        items = [widget.itemText(i) for i in range(widget.count())]
                        dflt = defaults_by_key.get(key)
                        dmatch = (
                            next((t for t in items if t.lower() == str(dflt).strip().lower()), None)
                            if dflt is not None and str(dflt).strip()
                            else None
                        )
                        if selected is not None and str(selected).strip():
                            want = str(selected).strip().lower()
                            match = next((t for t in items if t.lower() == want), None)
                            if match is not None:
                                widget.setCurrentText(match)
                            elif dmatch is not None:
                                widget.setCurrentText(dmatch)
                            elif items:
                                widget.setCurrentIndex(0)
                        elif dmatch is not None:
                            widget.setCurrentText(dmatch)
                        elif items:
                            widget.setCurrentIndex(0)
                        self._pending[key] = widget.currentText()
                        if key in {"palette", "heatmap_colorscale"} and key not in self._layout_opts:
                            self._layout_opts[key] = self._pending[key]
                            lw = self._extra_layout_fields.get(key)
                            if lw is not None:
                                try:
                                    lw.blockSignals(True)
                                    lw.setCurrentText(str(self._pending[key]))
                                    lw.blockSignals(False)
                                except Exception:
                                    pass
                except RuntimeError:
                    # The Generate page was rebuilt and the widget's C++ object is
                    # gone (Qt deletes the old tree). The fresh build already seeded
                    # itself from _pending, so there is nothing to push.
                    continue
                finally:
                    try:
                        widget.blockSignals(False)
                    except Exception:
                        pass
            self._sync_radial_target_controls()
        finally:
            self._suppress = _prev_suppress

    def prefill_layout(self, values):
        """Perform prefill layout."""
        super().prefill_layout(values)
        values = dict(values or {})
        defaults = getattr(self, "_extra_layout_defaults", {})
        for key, widget in self._extra_layout_fields.items():
            if key in values and values[key] is not None:
                val = values[key]
            elif key in {"palette", "heatmap_colorscale"} and self._pending.get(key):
                val = self._pending.get(key)
            else:
                val = defaults.get(key)
            if val is None:
                continue
            try:
                widget.blockSignals(True)
                if hasattr(widget, "_auto_chk"):
                    sval = str(val or "").strip()
                    is_auto = not sval or sval.lower() == "auto"
                    widget._auto_chk.blockSignals(True)
                    widget._auto_chk.setChecked(is_auto)
                    widget._auto_chk.blockSignals(False)
                    widget._retint(self._gauge_palette_color(key) if is_auto else sval)
                elif hasattr(widget, "_retint"):
                    widget._retint(str(val or ""))
                elif isinstance(widget, QCheckBox):
                    widget.setChecked(bool(val))
                elif isinstance(widget, QSpinBox):
                    widget.setValue(int(val))
                elif isinstance(widget, QLineEdit):
                    widget.setText("" if val is None else str(val))
                else:
                    items = [widget.itemText(i) for i in range(widget.count())]
                    sval = str(val)
                    if sval in items:
                        widget.setCurrentText(sval)
                    else:
                        ci = next((t for t in items if t.lower() == sval.lower()), None)
                        if ci is not None:
                            widget.setCurrentText(ci)
                        elif items:
                            widget.setCurrentIndex(0)
                widget.blockSignals(False)
                self._layout_opts[key] = val
            except Exception:
                try:
                    widget.blockSignals(False)
                except Exception:
                    pass

    def build_layout(self):
        """Clean, symmetrical 2-column Layout Options matching every other analysis chart."""
        root, rl = page_root()
        rl.addWidget(hint_label('\u2728 Live Preview \u2014 changes appear instantly on the chart \u2192'))
        cols = QWidget()
        cl = QHBoxLayout(cols)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(SECTION_GAP)
        left, ll_ = self._option_column()
        right, rr = self._option_column()

        # Shared Chart title (left column top)
        self._le_title = QLineEdit(str(self._layout_opts.get('title', '') or ''))
        self._le_title.setPlaceholderText('Chart title')
        self._le_title.textChanged.connect(lambda t: self._set_layout(title=t))
        ll_.addWidget(grid_row('Chart title', self._le_title))

        # Waterfall also has X-axis, Y-axis, and Show grid
        if self.family == "waterfall":
            self._le_x = QLineEdit(str(self._layout_opts.get('x_label', '') or ''))
            self._le_x.textChanged.connect(lambda t: self._set_layout(x_label=t))
            ll_.addWidget(grid_row('X-axis', self._le_x))
            self._le_y = QLineEdit(str(self._layout_opts.get('y_label', '') or ''))
            self._le_y.textChanged.connect(lambda t: self._set_layout(y_label=t))
            ll_.addWidget(grid_row('Y-axis', self._le_y))

        # Shared Units & Decimals (right column top)
        _u_row, _d_row = self._build_number_format_rows()
        rr.addWidget(_u_row)
        rr.addWidget(_d_row)

        pals = self._palette_choices()
        extras = {
            "sankey": [("palette", "Color palette", pals, "Node & gradient colour palette"),
                       ("sankey_orient", "Orientation", ["horizontal", "vertical"], "Flow direction"),
                       ("sankey_align", "Node alignment", ["justify", "left", "right"], "Horizontal node alignment"),
                       ("sankey_link_color", "Link color", ["gradient", "source", "target"], "How flow ribbons are coloured"),
                       ("sankey_node_gap", "Node gap (px)", [], "Vertical gap between nodes"),
                       ("sankey_node_width", "Node width (px)", [], "Width of node bars"),
                       ("sankey_iterations", "Layout iterations", [], "Edge-crossing relaxation passes"),
                       ("sankey_link_opacity", "Link opacity (%)", [], "Ribbon opacity percentage (10-100)"),
                       ("sankey_draggable", "Draggable nodes", "bool", "Allow dragging nodes interactively")],
            "sunburst": [("palette", "Color palette", pals, "Hierarchical slice palette"),
                         ("sunburst_node_click", "Drill behavior", ["rootToNode", "link", "false"], "Click zooms in or disables drill"),
                         ("sunburst_inner_radius", "Inner radius (%)", [], "Center hole size in percent"),
                         ("sunburst_sort", "Slice order", ["desc", "asc", "source"], "Sort slices by value or source"),
                         ("sunburst_label_rotate", "Label rotation", ["radial", "tangential", "horizontal"], "Orientation of ring labels")],
            "calendar_heatmap": [("heatmap_colorscale", "Color scale", list(COLORSCALES_ALL), "Continuous day intensity scale"),
                                 ("calendar_orient", "Orientation", ["horizontal", "vertical"], "Calendar strip direction"),
                                 ("calendar_week_start", "Week starts on", ["Monday", "Sunday"], "First day of each week"),
                                 ("calendar_cell_height", "Cell height (px)", [], "Day cell size in pixels"),
                                 ("show_colorbar", "Color scale bar", "bool", "Show continuous color scale"),
                                 ("colorbar_position", "Colorbar position", ["Bottom", "Top"], "Place continuous scale bar at bottom or top"),
                                 ("calendar_year_label", "Show year label", "bool", "Display the year title beside the calendar")],
            "waterfall": [("palette", "Color palette", pals, "Preset colour palette synced to Increase/Decrease/Total"),
                          ("increase_color", "Increase color", "color", "Positive step bar colour"),
                          ("decrease_color", "Decrease color", "color", "Negative step bar colour"),
                          ("total_color", "Total color", "color", "Start, subtotal & total bar colour"),
                          ("waterfall_start", "Starting value", [], "Opening baseline before step 1"),
                          ("waterfall_connectors", "Connector lines", "bool", "Draw dashed bridge connectors"),
                          ("waterfall_labels", "Show step labels", "bool", "Show formatted values on bars"),
                          ("show_legend", "Show legend", "bool", "Show Increase / Decrease / Total legend"),
                          ("legend_position", "Legend position", ["Top Right", "Top Left", "Top Center", "Bottom Center", "Bottom Left", "Bottom Right", "Left", "Right"], "Where the waterfall legend sits")],
            "funnel": [("palette", "Color palette", pals, "Stage slice colour palette"),
                       ("funnel_border_color", "Stage border", "color", "Border colour around stages"),
                       ("funnel_sort", "Stage order", ["none", "descending", "ascending"], "Keep sequence or sort by size"),
                       ("funnel_orient", "Orientation", ["vertical", "horizontal"], "Vertical pyramid or horizontal"),
                       ("funnel_label_mode", "Label content", ["val_pct_first", "value", "pct_first", "pct_prev", "dropoff"], "Value and conversion ratio shown"),
                       ("funnel_label_position", "Label placement", ["inside", "insideLeft", "insideRight", "outside"], "Where stage labels appear"),
                       ("funnel_gap", "Stage gap (px)", [], "Gap between stages"),
                       ("funnel_min_size", "Minimum width (%)", [], "Narrowest stage percentage"),
                       ("funnel_max_size", "Maximum width (%)", [], "Widest stage percentage"),
                       ("funnel_border_width", "Stage border width", [], "Border thickness around stages (px)"),
                       ("show_value_labels", "Show stage labels", "bool", "Display values and conversion ratios on stages")],
            "radial_gauge": [("palette", "Color palette", pals, "Gauge accent & zone colour palette"),
                             ("gauge_style", "Gauge style", ["progress", "zones", "speedometer"], "Progress arc, Red/Amber/Green zones, or Speedometer"),
                             ("gauge_arc", "Arc sweep (°)", ["220", "180", "270", "300"], "Sweep angle of the radial dial"),
                             ("gauge_min", "Min value", "float", "Scale minimum (leave blank for Auto)"),
                             ("gauge_max", "Max value", "float", "Scale maximum (leave blank for Auto)"),
                             # Legacy "gauge_target" removed from Layout to avoid duplicating Generate Target source/value.
                             ("gauge_value_color", "Accent color", "color_auto", "Progress arc & pointer colour (Auto follows Colour palette)"),
                             ("gauge_target_color", "Target color", "color_auto", "Goal marker pin colour (Auto follows Colour palette)"),
                             ("gauge_show_pointer", "Show needle pointer", "bool", "Display dial needle pointing to current value"),
                             ("gauge_show_progress", "Show progress arc", "bool", "Fill arc from minimum up to current value"),
                             ("gauge_show_ticks", "Show ticks && labels", "bool", "Display radial scale ticks and axis numbers")],
        }.get(self.family, [])

        self._extra_layout_fields = {}
        self._extra_layout_defaults = {}
        bool_defaults = {"show_colorbar": True, "waterfall_connectors": True, "waterfall_labels": True,
                         "sankey_draggable": True, "calendar_year_label": True, "show_legend": True, "show_value_labels": True,
                         "gauge_show_pointer": True, "gauge_show_progress": True, "gauge_show_ticks": True}
        color_defaults = {"increase_color": "#10b981", "decrease_color": "#ef4444",
                          "total_color": "#6366f1", "funnel_border_color": "#ffffff",
                          "gauge_value_color": "", "gauge_target_color": ""}
        numeric_defaults = {"sankey_node_gap": 10, "sankey_node_width": 18,
                            "sankey_iterations": 32,
                            "sunburst_inner_radius": 0, "waterfall_start": 0,
                            "calendar_cell_height": 18, "funnel_gap": 2,
                            "funnel_min_size": 0, "funnel_max_size": 100, "sankey_link_opacity": 48, "funnel_border_width": 1}

        built_rows = []
        for key, label, spec, hint_txt in extras:
            if spec == "color":
                dflt = color_defaults.get(key, "#6366f1")
                default = str(self._layout_opts.get(key, dflt))
                widget = color_swatch(default, lambda c, k=key: self._set_extra_layout(k, c))
                self._extra_layout_defaults[key] = dflt
                widget.setToolTip(hint_txt)
                row_w = grid_row(label, widget)
            elif spec == "color_auto":
                cur_val = str(self._layout_opts.get(key, "") or "").strip()
                is_auto = not cur_val or cur_val.lower() == "auto"
                preview_hex = self._gauge_palette_color(key) if is_auto else cur_val
                auto_chk = QCheckBox("Auto")
                auto_chk.setChecked(is_auto)
                auto_chk.setToolTip("Follow the selected Colour palette automatically")
                def _on_auto_pick(c, k=key, chk=auto_chk):
                    chk.blockSignals(True)
                    chk.setChecked(False)
                    chk.blockSignals(False)
                    self._set_extra_layout(k, c)
                widget = color_swatch(preview_hex, _on_auto_pick)
                widget._auto_chk = auto_chk
                def _on_auto_toggled(checked, k=key, sw=widget):
                    if checked:
                        sw._retint(self._gauge_palette_color(k))
                        self._set_extra_layout(k, "")
                    else:
                        self._set_extra_layout(k, str(sw._color_value or self._gauge_palette_color(k)))
                auto_chk.toggled.connect(_on_auto_toggled)
                self._extra_layout_defaults[key] = ""
                widget.setToolTip(hint_txt)
                pair = QWidget()
                pl_ = QHBoxLayout(pair)
                pl_.setContentsMargins(0, 0, 0, 0)
                pl_.setSpacing(8)
                pl_.addWidget(auto_chk)
                pl_.addWidget(widget)
                pl_.addStretch()
                row_w = grid_row(label, pair)
            elif spec == "bool":
                dflt = bool_defaults.get(key, True)
                widget = QCheckBox(label)
                widget.setChecked(bool(self._layout_opts.get(key, dflt)))
                widget.setToolTip(hint_txt)
                widget.toggled.connect(lambda v, k=key: self._set_extra_layout(k, bool(v)))
                self._extra_layout_defaults[key] = dflt
                row_w = self._check_row(widget)
            elif spec == "float":
                widget = QLineEdit(str(self._layout_opts.get(key, "") or ""))
                cap_widget(widget, 200)
                widget.setPlaceholderText("Auto" if key != "gauge_target" else "None / from Target col")
                widget.setToolTip(hint_txt)
                widget.textChanged.connect(lambda t, k=key: self._set_extra_layout(k, t.strip()))
                self._extra_layout_defaults[key] = ""
                row_w = grid_row(label, widget)
            elif isinstance(spec, list) and spec:
                widget = QComboBox()
                cap_widget(widget, 200)
                widget.addItems(spec)
                if key == "palette":
                    from desktop.widgets.analysis_settings.base import apply_palette_swatches
                    apply_palette_swatches(widget)
                fb_val = self._pending.get(key, spec[0]) if key in {"palette", "heatmap_colorscale"} else spec[0]
                if key == "heatmap_colorscale" and not fb_val:
                    fb_val = "Blues"
                dflt = fb_val or spec[0]
                default = self._layout_opts.get(key, dflt)
                if str(default) in spec:
                    widget.setCurrentText(str(default))
                widget.setToolTip(hint_txt)
                widget.currentTextChanged.connect(lambda v, k=key: self._set_extra_layout(k, v))
                self._extra_layout_defaults[key] = dflt
                row_w = grid_row(label, widget)
            else:
                widget = QSpinBox()
                cap_widget(widget, 200)
                if key == "sunburst_inner_radius":
                    widget.setRange(0, 70)
                elif key == "sankey_link_opacity":
                    widget.setRange(10, 100)
                elif key.startswith("sankey_"):
                    widget.setRange(0 if key.endswith("iterations") else 4,
                                    64 if key.endswith("iterations") else 80)
                elif key == "funnel_border_width":
                    widget.setRange(0, 8)
                elif key == "calendar_cell_height":
                    widget.setRange(8, 48)
                elif key in {"funnel_min_size", "funnel_max_size"}:
                    widget.setRange(0 if key == "funnel_min_size" else 1, 100)
                elif key == "funnel_gap":
                    widget.setRange(0, 40)
                else:
                    widget.setRange(-1000000000, 1000000000)
                dflt = numeric_defaults.get(key, 0)
                default = self._layout_opts.get(key, dflt)
                widget.setValue(int(default))
                widget.setToolTip(hint_txt)
                def _on_int_extra(v, k=key):
                    if k == "funnel_min_size":
                        max_w = self._extra_layout_fields.get("funnel_max_size")
                        if max_w is not None and int(v) > int(max_w.value()):
                            max_w.setValue(int(v))
                    elif k == "funnel_max_size":
                        min_w = self._extra_layout_fields.get("funnel_min_size")
                        if min_w is not None and int(v) < int(min_w.value()):
                            min_w.setValue(int(v))
                    self._set_extra_layout(k, v)
                widget.valueChanged.connect(_on_int_extra)
                self._extra_layout_defaults[key] = dflt
                row_w = grid_row(label, widget)
            self._extra_layout_fields[key] = widget
            built_rows.append(row_w)

        # Balance rows symmetrically across left & right columns
        left_existing = ll_.count()
        right_existing = rr.count()
        total = left_existing + right_existing + len(built_rows)
        left_target = (total + 1) // 2
        left_take = max(0, min(len(built_rows), left_target - left_existing))
        for rw in built_rows[:left_take]:
            ll_.addWidget(rw)
        for rw in built_rows[left_take:]:
            rr.addWidget(rw)

        if self.family == "waterfall":
            self._ck_grid = QCheckBox('Show grid')
            self._ck_grid.setChecked(bool(self._layout_opts.get('show_grid', True)))
            self._ck_grid.toggled.connect(lambda v: self._set_layout(show_grid=bool(v)))
            rr.addWidget(self._check_row(self._ck_grid))

        ll_.addStretch()
        rr.addStretch()
        cl.addWidget(left, stretch=1)
        cl.addWidget(right, stretch=1)
        rl.addWidget(cols)
        rl.addStretch()
        return root

    _value_size_default = 11
    _value_size_range = (8, 36)
    _value_section_title = "Data values"
    _masked_typo_rows = {"axis_title_size", "axis_title_color", "axis_tick_size", "axis_tick_color",
                         "legend_item_size", "legend_item_color"}

    def build_typography(self):
        """Build typography with global Data values (Value size & Value color) controls."""
        root = super().build_typography()
        # CategoricalSettings adds Value label size/color; AdvancedChartSettings
        # renders its own Data values (Value size / Value color) section with
        # per-family bounds, so mask the inherited duplicates.
        self._mask_rows(root, ("value_label_size", "value_label_color"))
        self._vls_spin = None
        self._ck_vl_auto = None
        self._sw_vl_col = None
        if self._masked_typo_rows:
            self._mask_rows(root, self._masked_typo_rows)
        from .base import grid_row, section_label, slider_with_readout
        column = next((child for child in root.findChildren(QWidget)
                       if child.property('option_column') is True), None)
        layout = column.layout() if column is not None else None
        if layout is None:
            return root
        lo, hi = self._value_size_range
        raw_val = self._typo_opts.get("value_label_size")
        if self.family == "radial_gauge" and not self._typo_opts.get("value_label_size_explicit") and raw_val in (None, "", 11):
            init_size = int(self._value_size_default)
        else:
            try:
                init_size = int(raw_val if raw_val is not None else self._value_size_default)
            except (TypeError, ValueError):
                init_size = int(self._value_size_default)
        init_size = max(lo, min(hi, init_size))
        sec_hdr = section_label(self._value_section_title)
        val_size = slider_with_readout(lo, hi, init_size)
        self._val_size_slider = val_size._as_slider
        self._val_size_spin = val_size._as_spin
        self._val_size_spin.valueChanged.connect(
            lambda v: self._set_typo(value_label_size=int(v), value_label_size_explicit=True)
        )
        val_color_row, self._ck_valauto, self._sw_valcol = self._auto_color_control(
            'value_label_color', 'Value color', label_w=120
        )
        insert_at = layout.count()
        if insert_at > 0 and layout.itemAt(insert_at - 1).spacerItem() is not None:
            insert_at -= 1
        for w in (sec_hdr, grid_row("Value size", val_size, 120), val_color_row):
            layout.insertWidget(insert_at, w)
            insert_at += 1
        return root

    def prefill_typography(self, values):
        """Prefill typography including Value size and Value color controls."""
        super().prefill_typography(values)
        vals = dict(values or {})
        lo, hi = self._value_size_range
        spin = getattr(self, "_val_size_spin", None)
        if spin is not None:
            raw_val = vals.get("value_label_size", self._typo_opts.get("value_label_size"))
            if self.family == "radial_gauge" and not vals.get("value_label_size_explicit") and raw_val in (None, "", 11):
                target = int(self._value_size_default)
            else:
                try:
                    target = int(raw_val if raw_val is not None else self._value_size_default)
                except (TypeError, ValueError):
                    target = int(self._value_size_default)
            target = max(lo, min(hi, target))
            try:
                spin.blockSignals(True)
                spin.setValue(target)
                spin.blockSignals(False)
            except RuntimeError:
                pass
        val_auto = getattr(self, "_ck_valauto", None)
        val_swatch = getattr(self, "_sw_valcol", None)
        if val_auto is not None and val_swatch is not None:
            current = str(self._typo_opts.get("value_label_color", "auto") or "auto")
            is_auto = current.lower() in ("", "auto", "none")
            try:
                val_auto.blockSignals(True)
                val_auto.setChecked(is_auto)
                val_auto.blockSignals(False)
                val_swatch.setEnabled(not is_auto)
                if hasattr(val_swatch, "_retint"):
                    val_swatch._retint("auto" if is_auto else current)
            except RuntimeError:
                pass

    def collect_typography(self):
        """Collect typography including Value size and Value color controls."""
        opts = super().collect_typography()
        spin = getattr(self, "_val_size_spin", None)
        if spin is not None:
            try:
                opts["value_label_size"] = int(spin.value())
            except RuntimeError:
                pass
        val_auto = getattr(self, "_ck_valauto", None)
        val_swatch = getattr(self, "_sw_valcol", None)
        if val_auto is not None and val_swatch is not None:
            try:
                if val_auto.isChecked():
                    opts["value_label_color"] = "auto"
                else:
                    val = str(getattr(val_swatch, "_color_value", val_swatch.text()) or "").strip()
                    opts["value_label_color"] = "auto" if val.lower() in ("", "auto", "none") else val
            except RuntimeError:
                pass
        if self._typo_opts.get("value_label_size_explicit"):
            opts["value_label_size_explicit"] = True
        self._typo_opts.update(opts)
        return dict(self._typo_opts)

    def _gauge_palette_color(self, key: str) -> str:
        """Return the preview swatch hex for a gauge auto-colour from the active palette."""
        try:
            from modules.charts import PALETTES, theme_palette
            pal_name = str(self._layout_opts.get("palette") or self._pending.get("palette") or "")
            colors = PALETTES.get(pal_name) or theme_palette()
            if isinstance(colors, (list, tuple)) and colors:
                if key == "gauge_target_color":
                    return str(colors[2] if len(colors) > 2 else colors[-1])
                return str(colors[0])
        except Exception:
            pass
        return "#f97316" if key == "gauge_target_color" else "#6366f1"

    def _set_extra_layout(self, key, value):
        """Set extra layout."""
        self._layout_opts[key] = value
        if key in {"palette", "heatmap_colorscale"}:
            self._pending[key] = value
            gw = self._extra_fields.get(key)
            if gw is not None:
                try:
                    gw.blockSignals(True)
                    gw.setCurrentText(str(value))
                    gw.blockSignals(False)
                except Exception:
                    try:
                        gw.blockSignals(False)
                    except Exception:
                        pass
            if key == "palette":
                # Re-sync Auto gauge colours to the newly chosen palette so palette
                # selection always updates the gauge cleanly without fighting overrides.
                for gkey, gwidget in getattr(self, "_extra_layout_fields", {}).items():
                    if hasattr(gwidget, "_auto_chk"):
                        gwidget._auto_chk.blockSignals(True)
                        gwidget._auto_chk.setChecked(True)
                        gwidget._auto_chk.blockSignals(False)
                        gwidget._retint(self._gauge_palette_color(gkey))
                        self._layout_opts[gkey] = ""
        self._dirty = True
        if not getattr(self, "_suppress", False):
            self.values_changed.emit({"layout": dict(self._layout_opts), "discrete": True})

    def collect_layout(self):
        """Collect layout."""
        opts = super().collect_layout()
        for key, widget in getattr(self, "_extra_layout_fields", {}).items():
            try:
                if hasattr(widget, "_auto_chk"):
                    opts[key] = "" if widget._auto_chk.isChecked() else str(widget._color_value or "").strip()
                elif hasattr(widget, "_color_value"):
                    opts[key] = str(widget._color_value or "").strip()
                elif isinstance(widget, QCheckBox):
                    opts[key] = bool(widget.isChecked())
                elif isinstance(widget, QSpinBox):
                    opts[key] = widget.value()
                elif isinstance(widget, QLineEdit):
                    opts[key] = str(widget.text() or "").strip()
                else:
                    opts[key] = str(widget.currentText() or "").strip()
            except Exception:
                pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)


class SankeySettings(AdvancedChartSettings): family = "sankey"
class SunburstSettings(AdvancedChartSettings): family = "sunburst"
class CalendarHeatmapSettings(AdvancedChartSettings): family = "calendar_heatmap"
class WaterfallSettings(AdvancedChartSettings):
    family = "waterfall"
    _masked_typo_rows = set()

class FunnelSettings(AdvancedChartSettings): family = "funnel"
class RadialGaugeSettings(AdvancedChartSettings):
    family = "radial_gauge"
    _value_size_default = 24
    _value_size_range = (8, 48)
    _masked_typo_rows = {"axis_title_size", "axis_title_color", "legend_item_size", "legend_item_color"}
class RoseSettings(PieChartSettings):
    family = "nightingale_rose"
    _mask_number_format = False

    def build_layout(self):
        """Build layout."""
        root = super().build_layout()
        self._mask_rows(root, {"Donut", "Center value", "center_total_precision"})
        self._dh_spin = None
        self._cb_center_total = None
        self._sb_center_prec = None
        self._layout_opts["donut_hole"] = 0.0
        self._layout_opts["donut_center_total"] = False
        choices = ["area", "radius"]
        widget = QComboBox()
        cap_widget(widget, 200)
        widget.addItems(choices)
        widget.setCurrentText(str(self._layout_opts.get("rose_type", "area")))
        widget.setToolTip("Area = slice area (recommended); Radius = linear radius")
        widget.currentTextChanged.connect(lambda value: self._set_layout(discrete=True, rose_type=value))
        self._rose_mode = widget
        self._add_option_row(root, grid_row("Rose mode", widget))
        self._ck_rose_legend = QCheckBox("Show legend")
        self._ck_rose_legend.setChecked(bool(self._layout_opts.get("show_legend", True)))
        self._ck_rose_legend.toggled.connect(lambda v: self._set_layout(discrete=True, show_legend=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_rose_legend, row_key="show_legend"))
        return root

    def build_typography(self):
        """Build typography."""
        root = super().build_typography()
        self._mask_rows(root, {"Donut total size", "Donut total color", "Donut total font", "Donut total style"})
        self._pie_center_size = None
        self._ck_center_auto = None
        self._pie_center_color = None
        self._pie_center_font = None
        self._pie_center_style = None
        return root

    def prefill_layout(self, values):
        """Perform prefill layout."""
        sanitized = {**dict(values or {}), "donut_hole": 0.0, "donut_center_total": False}
        super().prefill_layout(sanitized)
        mode = str(sanitized.get("rose_type", "area"))
        w = getattr(self, "_rose_mode", None)
        if w is not None:
            try:
                w.blockSignals(True)
                if mode in [w.itemText(i) for i in range(w.count())]:
                    w.setCurrentText(mode)
                else:
                    w.setCurrentIndex(0)
                w.blockSignals(False)
            except Exception:
                pass
        self._layout_opts["rose_type"] = mode
        self._layout_opts["donut_hole"] = 0.0
        self._layout_opts["donut_center_total"] = False

    def collect_layout(self):
        """Collect layout."""
        opts = super().collect_layout()
        opts["donut_hole"] = 0.0
        opts["donut_center_total"] = False
        if getattr(self, "_rose_mode", None) is not None:
            try:
                opts["rose_type"] = str(self._rose_mode.currentText() or "").strip()
            except Exception:
                pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)
