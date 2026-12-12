"""Generate and display controls for the new ECharts visual families."""
from __future__ import annotations

from PySide6.QtWidgets import QCheckBox, QComboBox, QSpinBox, QWidget, QVBoxLayout

from .base import FlowGrid, GEN_W, HINT_GAP, cap_widget, color_swatch, hint_label, multi_select_combo, section_box
from .categorical import CategoricalSettings
from .correlation import COLORSCALES_ALL
from .pie_chart import PieChartSettings

ADV_AGGS = ["Sum", "Avg", "Median", "Count", "Min", "Max", "Distinct Count", "Row count"]
_DFLT_PALS = ["Default Blue-Purple", "Vibrant", "Ocean", "Sunset", "Earth", "Pastel", "Colorblind Safe"]


class AdvancedChartSettings(CategoricalSettings):
    family = ""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._extra_fields = {}
        self._extra_layout_fields = {}

    def _palette_choices(self):
        pals = [str(p) for p in (getattr(self, "_palette_names", None) or []) if str(p).strip()]
        if pals:
            return pals
        try:
            from modules.charts import PALETTES
            if PALETTES:
                return list(PALETTES.keys())
        except Exception:
            pass
        return list(_DFLT_PALS)

    def _choices(self):
        dims = list(self._group_cols or [])
        all_cols = list(self._all_cols or dims)
        nums = list(self._num_cols or [])
        pals = self._palette_choices()
        if self.family == "sankey":
            return [("source_col", dims, dims[0] if dims else ""),
                    ("target_col", dims, dims[1] if len(dims) > 1 else ""),
                    ("stage3_col", ["None"] + dims, "None"),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("entity_col", ["None"] + all_cols, "None"),
                    ("top_n", ["30", "60", "120", "250", "All"], "120"),
                    ("palette", pals, pals[0])]
        if self.family == "sunburst":
            return [("path_cols", dims, dims[:3]),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("null_policy", ["exclude", "unknown"], "exclude"),
                    ("top_n", ["10", "15", "25", "50", "All"], "15"),
                    ("palette", pals, pals[0])]
        if self.family == "calendar_heatmap":
            dt = list(self._dt_cols or [])
            dates = dt + [c for c in dims if c not in dt]
            return [("date_col", dates, dates[0] if dates else ""),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("missing_policy", ["blank", "zero"], "blank"),
                    ("color_scale_mode", ["minmax", "robust"], "minmax"),
                    ("heatmap_colorscale", list(COLORSCALES_ALL), "Blues")]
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
                    ("top_n", ["25", "60", "120", "All"], "60"),
                    ("palette", pals, pals[0])]
        if self.family == "funnel":
            return [("x", dims, dims[0] if dims else ""),
                    ("value_col", ["Row count"] + nums, nums[0] if nums else "Row count"),
                    ("agg", ADV_AGGS, "Sum"),
                    ("order_mode", ["source", "order_col", "value_desc", "value_asc"], "source"),
                    ("order_col", ["None"] + all_cols, "None"),
                    ("entity_col", ["None"] + all_cols, "None"),
                    ("segment_col", ["None"] + dims, "None"),
                    ("top_n", ["20", "60", "120", "All"], "60"),
                    ("palette", pals, pals[0])]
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
            'value_col': ('Value column', 'Flow or step metric (or Row count)'),
            'agg': ('Aggregation', 'Sum, Avg, Median, Count, or Distinct'),
            'entity_col': ('Entity ID (Distinct)', 'ID column for Distinct Count'),
            'path_cols': ('Hierarchy columns', 'Outer-most to inner-most rings'),
            'null_policy': ('Null path handling', 'Exclude or group as Unknown'),
            'top_n': ('Max items / cap', 'Limit items kept per level'),
            'date_col': ('Date column', 'Calendar date column'),
            'missing_policy': ('Missing days', 'Leave blank or zero-fill days'),
            'color_scale_mode': ('Colour scale range', 'Full Min-Max or Robust P5-P95'),
            'location_col': ('Location column', 'Column holding place names'),
            'x': ('Category / Stage', 'Steps or stages in sequence'),
            'order_mode': ('Step / stage order', 'Keep source order or sort'),
            'order_col': ('Order column', 'Column defining step sequence'),
            'step_type_col': ('Step type column', 'Start, Delta, Subtotal, or Total'),
            'breakdown_col': ('Driver column', 'Tooltip contributor breakdown'),
            'segment_col': ('Segment column', 'Split stage tooltip by segment'),
            'palette': ('Colour palette', 'Palette for chart elements'),
            'heatmap_colorscale': ('Colour scale', 'Continuous day intensity ramp'),
        }
        for key, choices, default in self._choices():
            want = self._pending.get(key, default)
            if key == "path_cols":
                widget = multi_select_combo(choices)
                sel = [c for c in (want if isinstance(want, (list, tuple)) else [want]) if c in choices]
                widget.set_selection(sel or default)
                widget.selection_changed.connect(lambda selected, k=key: self._on_extra(k, selected))
                selected_val = widget.current_selected()
            else:
                widget = QComboBox()
                str_choices = [str(item) for item in choices] or [""]
                widget.addItems(str_choices)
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
        return root

    def build_generate(self):
        # These families have a different semantic field set from a
        # categorical bar. Building the inherited eight-field form and hiding
        # it leaves stale controls in the object tree and makes collect/prefill
        # disagree with what the user sees.
        self._build()
        self._extra_fields = {}
        root = self._build_advanced_generate()
        return root

    def _on_extra(self, key, value):
        self._pending[key] = list(value) if key == "path_cols" else value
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
        self._mark_dirty(emit=True)

    def collect_values(self):
        values = dict(super().collect_values())
        for key in ("source_col", "target_col", "stage3_col", "stage4_col",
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
        super().prefill(values)
        values = dict(values or {})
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
                    if selected:
                        widget.set_selection(selected)
                    self._pending[key] = widget.current_selected()
                else:
                    if selected is not None and str(selected).strip():
                        want = str(selected).strip().lower()
                        items = [widget.itemText(i) for i in range(widget.count())]
                        match = next((t for t in items if t.lower() == want), None)
                        if match is not None:
                            widget.setCurrentText(match)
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

    def prefill_layout(self, values):
        super().prefill_layout(values)
        values = dict(values or {})
        for key, widget in self._extra_layout_fields.items():
            if key not in values:
                continue
            try:
                widget.blockSignals(True)
                if hasattr(widget, "_retint"):
                    widget._retint(str(values[key] or ""))
                elif isinstance(widget, QCheckBox):
                    widget.setChecked(bool(values[key]))
                elif isinstance(widget, QSpinBox):
                    widget.setValue(int(values[key]))
                else:
                    widget.setCurrentText(str(values[key]))
                widget.blockSignals(False)
                self._layout_opts[key] = values[key]
            except Exception:
                try:
                    widget.blockSignals(False)
                except Exception:
                    pass

    def build_layout(self):
        root = super().build_layout()
        from .base import page_root, grid_row
        # The categorical template is reused only for its shared shell. These
        # renderer-independent rows do not make sense for flow, hierarchy,
        # calendar, funnel, or map visuals, so remove them from the form rather
        # than leaving controls that appear to work but cannot affect options.
        # The categorical template's axis / value-label rows were split once
        # the dual-axis work landed: the single "Show value labels" checkbox
        # became the "Value labels" + "Secondary labels" rows, and the axis
        # rows became "Y-axis (left)" + "Y-axis (right)". Masks naming the old
        # strings silently stopped matching, leaking axis, label and line
        # controls into chart types that cannot render any of them. The names
        # below are the CURRENT row labels.
        _AXIS_FAMILY = {"Y-axis (left)", "Y-axis (right)",
                        "Value labels", "Secondary labels",
                        "Primary Y-axis labels", "Secondary Y-axis labels"}
        irrelevant = {
            "sankey": {"X-axis", "Legend title", "Legend position",
                       "Legend layout", "Click", "Label pos",
                       "Bar mode", "Bar gap", "Show grid", "Show border",
                       "Line width"} | _AXIS_FAMILY,
            "sunburst": {"X-axis", "Legend title", "Legend position",
                         "Legend layout", "Click", "Label pos",
                         "Bar mode", "Bar gap", "Show grid", "Show border",
                         "Line width"} | _AXIS_FAMILY,
            "calendar_heatmap": {"X-axis", "Legend title", "Legend position",
                                 "Legend layout", "Click", "Label pos",
                                 "Bar mode", "Bar gap", "Show grid", "Show border",
                                 "Line width"} | _AXIS_FAMILY,
            "waterfall": {"Legend title", "Legend position", "Legend layout",
                          "Click", "Label pos", "Bar mode", "Bar gap",
                          "Show border", "Line width",
                          "Y-axis (right)", "Secondary labels",
                          "Secondary Y-axis labels",
                          "Value labels", "Primary Y-axis labels"},
            "funnel": {"X-axis", "Legend title", "Legend position",
                       "Legend layout", "Click", "Label pos", "Bar mode", "Bar gap",
                       "Show grid", "Show border", "Line width"} | _AXIS_FAMILY,
        }
        self._mask_rows(root, irrelevant.get(self.family, set()))
        pals = self._palette_choices()
        extras = {
            "sankey": [("palette", "Colour palette", pals, "Node & gradient colour palette"),
                       ("sankey_orient", "Orientation", ["horizontal", "vertical"], "Flow direction"),
                       ("sankey_align", "Node alignment", ["justify", "left", "right"], "Horizontal node alignment"),
                       ("sankey_link_color", "Link colour", ["gradient", "source", "target"], "How flow ribbons are coloured"),
                       ("sankey_node_gap", "Node gap (px)", [], "Vertical gap between nodes"),
                       ("sankey_node_width", "Node width (px)", [], "Width of node bars"),
                       ("sankey_iterations", "Layout iterations", [], "Edge-crossing relaxation passes")],
            "sunburst": [("palette", "Colour palette", pals, "Hierarchical slice palette"),
                         ("sunburst_node_click", "Drill behavior", ["rootToNode", "link", "false"], "Click zooms in or disables drill"),
                         ("sunburst_inner_radius", "Inner radius (%)", [], "Center hole size in percent"),
                         ("sunburst_sort", "Slice order", ["desc", "asc", "source"], "Sort slices by value or source"),
                         ("sunburst_label_rotate", "Label rotation", ["radial", "tangential", "horizontal"], "Orientation of ring labels")],
            "calendar_heatmap": [("heatmap_colorscale", "Colour scale", list(COLORSCALES_ALL), "Continuous day intensity scale"),
                                 ("calendar_orient", "Orientation", ["horizontal", "vertical"], "Calendar strip direction"),
                                 ("calendar_week_start", "Week starts on", ["Monday", "Sunday"], "First day of each week"),
                                 ("calendar_cell_height", "Cell height (px)", [], "Day cell size in pixels"),
                                 ("show_colorbar", "Colour scale bar", "bool", "Show continuous colour scale")],
            "waterfall": [("increase_color", "Increase colour", "color", "Positive step bar colour"),
                          ("decrease_color", "Decrease colour", "color", "Negative step bar colour"),
                          ("total_color", "Total colour", "color", "Start, subtotal & total bar colour"),
                          ("waterfall_start", "Starting value", [], "Opening baseline before step 1"),
                          ("waterfall_connectors", "Connector lines", "bool", "Draw dashed bridge connectors"),
                          ("waterfall_labels", "Show step labels", "bool", "Show formatted values on bars")],
            "funnel": [("palette", "Colour palette", pals, "Stage slice colour palette"),
                       ("funnel_border_color", "Stage border", "color", "Border colour around stages"),
                       ("funnel_sort", "Stage order", ["none", "descending", "ascending"], "Keep sequence or sort by size"),
                       ("funnel_orient", "Orientation", ["vertical", "horizontal"], "Vertical pyramid or horizontal"),
                       ("funnel_label_mode", "Label content", ["val_pct_first", "value", "pct_first", "pct_prev", "dropoff"], "Value and conversion ratio shown"),
                       ("funnel_label_position", "Label placement", ["inside", "insideLeft", "insideRight", "outside"], "Where stage labels appear"),
                       ("funnel_gap", "Stage gap (px)", [], "Gap between stages"),
                       ("funnel_min_size", "Minimum width (%)", [], "Narrowest stage percentage"),
                       ("funnel_max_size", "Maximum width (%)", [], "Widest stage percentage")],
            "nightingale_rose": [("rose_type", "Rose mode", ["area", "radius"], "Area = equal angle; Radius = scaled radius")],
        }.get(self.family, [])
        if not extras:
            return root
        flow = FlowGrid()
        self._extra_layout_fields = {}
        bool_defaults = {"show_colorbar": True, "waterfall_connectors": True, "waterfall_labels": True}
        color_defaults = {"increase_color": "#10b981", "decrease_color": "#ef4444",
                          "total_color": "#6366f1", "funnel_border_color": "#ffffff"}
        numeric_defaults = {"sankey_node_gap": 10, "sankey_node_width": 18,
                            "sankey_iterations": 32,
                            "sunburst_inner_radius": 0, "waterfall_start": 0,
                            "calendar_cell_height": 18, "funnel_gap": 2,
                            "funnel_min_size": 0, "funnel_max_size": 100}
        for key, label, spec, hint_txt in extras:
            if spec == "color":
                default = str(self._layout_opts.get(key, color_defaults.get(key, "#6366f1")))
                widget = color_swatch(default, lambda c, k=key: self._set_extra_layout(k, c))
            elif spec == "bool":
                widget = QCheckBox(label)
                default = bool(self._layout_opts.get(key, bool_defaults.get(key, True)))
                widget.setChecked(default)
                widget.toggled.connect(lambda v, k=key: self._set_extra_layout(k, bool(v)))
            elif isinstance(spec, list) and spec:
                widget = QComboBox()
                widget.addItems(spec)
                fb_val = self._pending.get(key, spec[0]) if key in {"palette", "heatmap_colorscale"} else spec[0]
                if key == "heatmap_colorscale" and not fb_val:
                    fb_val = "Blues"
                default = self._layout_opts.get(key, fb_val)
                if str(default) in spec:
                    widget.setCurrentText(str(default))
                widget.currentTextChanged.connect(lambda v, k=key: self._set_extra_layout(k, v))
            else:
                widget = QSpinBox()
                if key == "sunburst_inner_radius":
                    widget.setRange(0, 70)
                elif key.startswith("sankey_"):
                    widget.setRange(0 if key.endswith("iterations") else 4,
                                    64 if key.endswith("iterations") else 80)
                elif key == "calendar_cell_height":
                    widget.setRange(8, 48)
                elif key in {"funnel_min_size", "funnel_max_size"}:
                    widget.setRange(0 if key == "funnel_min_size" else 1, 100)
                elif key == "funnel_gap":
                    widget.setRange(0, 40)
                else:
                    widget.setRange(-1000000000, 1000000000)
                default = self._layout_opts.get(key, numeric_defaults.get(key, 0))
                widget.setValue(int(default))
                widget.valueChanged.connect(lambda v, k=key: self._set_extra_layout(k, v))
            if spec != "color":
                cap_widget(widget, GEN_W)
            self._extra_layout_fields[key] = widget
            body = QWidget()
            lay = QVBoxLayout(body)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.addWidget(widget)
            flow.add_section(section_box(label, body, hint_txt))
        root.layout().insertWidget(max(0, root.layout().count() - 1), flow)
        return root

    def build_typography(self):
        root = super().build_typography()
        self._mask_rows(root, {"Title size", "Title color", "Axis size", "Axis color",
                               "Legend size", "Legend color"})
        return root

    def _set_extra_layout(self, key, value):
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
        self._dirty = True
        self.values_changed.emit({"layout": dict(self._layout_opts), "discrete": True})

    def collect_layout(self):
        opts = super().collect_layout()
        for key, widget in getattr(self, "_extra_layout_fields", {}).items():
            try:
                if hasattr(widget, "_color_value"):
                    opts[key] = str(widget._color_value or "").strip()
                elif isinstance(widget, QCheckBox):
                    opts[key] = bool(widget.isChecked())
                elif isinstance(widget, QSpinBox):
                    opts[key] = widget.value()
                else:
                    opts[key] = str(widget.currentText() or "").strip()
            except Exception:
                pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)


class SankeySettings(AdvancedChartSettings): family = "sankey"
class SunburstSettings(AdvancedChartSettings): family = "sunburst"
class CalendarHeatmapSettings(AdvancedChartSettings): family = "calendar_heatmap"
class GlobeMapSettings(AdvancedChartSettings): family = "globe_extruded_map"
class WaterfallSettings(AdvancedChartSettings): family = "waterfall"
class FunnelSettings(AdvancedChartSettings): family = "funnel"
class RoseSettings(PieChartSettings):
    family = "nightingale_rose"

    def build_layout(self):
        root = super().build_layout()
        self._mask_rows(root, {"Donut", "Centre total"})
        self._layout_opts["donut_hole"] = 0.0
        self._layout_opts["donut_center_total"] = False
        flow = FlowGrid()
        choices = ["area", "radius"]
        widget = QComboBox()
        widget.addItems(choices)
        widget.setCurrentText(str(self._layout_opts.get("rose_type", "area")))
        widget.currentTextChanged.connect(lambda value: self._set_layout(rose_type=value))
        cap_widget(widget, GEN_W)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(widget)
        flow.add_section(section_box("Rose mode", body, "Area = slice area (recommended); Radius = linear radius"))

        pals = [str(p) for p in (getattr(self, "_palette_names", None) or []) if str(p).strip()] or list(_DFLT_PALS)
        pal_combo = QComboBox()
        pal_combo.addItems(pals)
        pal_cur = self._layout_opts.get("palette") or self._pending.get("palette") or pals[0]
        if str(pal_cur) in pals:
            pal_combo.setCurrentText(str(pal_cur))
        def _on_rose_layout_palette(val):
            self._pending["palette"] = val
            gc = getattr(self, "_combo_palette", None)
            if gc is not None:
                try:
                    gc.blockSignals(True)
                    gc.setCurrentText(str(val))
                    gc.blockSignals(False)
                except Exception:
                    pass
            self._set_layout(discrete=True, palette=val)
        pal_combo.currentTextChanged.connect(_on_rose_layout_palette)
        cap_widget(pal_combo, GEN_W)
        pbody = QWidget()
        play = QVBoxLayout(pbody)
        play.setContentsMargins(0, 0, 0, 0)
        play.addWidget(pal_combo)
        flow.add_section(section_box("Colour palette", pbody, "Palette used across rose petals"))
        root.layout().insertWidget(max(0, root.layout().count() - 1), flow)
        self._rose_mode = widget
        self._rose_palette = pal_combo
        return root

    def _on_palette(self, text):
        super()._on_palette(text)
        self._layout_opts["palette"] = str(text)
        rp = getattr(self, "_rose_palette", None)
        if rp is not None:
            try:
                rp.blockSignals(True)
                rp.setCurrentText(str(text))
                rp.blockSignals(False)
            except Exception:
                pass

    def build_typography(self):
        root = super().build_typography()
        self._mask_rows(root, {"Donut total size", "Donut total color"})
        return root

    def prefill_layout(self, values):
        sanitized = {**dict(values or {}), "donut_hole": 0.0, "donut_center_total": False}
        super().prefill_layout(sanitized)
        mode = str(sanitized.get("rose_type", "area"))
        w = getattr(self, "_rose_mode", None)
        if w is not None:
            try:
                w.blockSignals(True)
                w.setCurrentText(mode)
                w.blockSignals(False)
            except Exception:
                pass
        pal = sanitized.get("palette") or self._pending.get("palette")
        rp = getattr(self, "_rose_palette", None)
        if rp is not None and pal:
            try:
                rp.blockSignals(True)
                rp.setCurrentText(str(pal))
                rp.blockSignals(False)
            except Exception:
                pass
            self._layout_opts["palette"] = str(pal)
        self._layout_opts["rose_type"] = mode
        self._layout_opts["donut_hole"] = 0.0
        self._layout_opts["donut_center_total"] = False

    def collect_layout(self):
        opts = super().collect_layout()
        opts["donut_hole"] = 0.0
        opts["donut_center_total"] = False
        if getattr(self, "_rose_mode", None) is not None:
            try:
                opts["rose_type"] = str(self._rose_mode.currentText() or "").strip()
            except Exception:
                pass
        if getattr(self, "_rose_palette", None) is not None:
            try:
                opts["palette"] = str(self._rose_palette.currentText() or "").strip()
            except Exception:
                pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)
