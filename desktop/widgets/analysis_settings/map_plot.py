"""Controls for offline Natural Earth, WebGL, coordinate, and vector maps.

Provides low-code/no-code authoring with automatic geographic role detection,
context-sensitive field wells, Basic/Advanced progressive disclosure, thematic
classification/normalization, and custom unmatched-region alias mapping.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from .base import (
    FlowGrid, GEN_W, HINT_GAP, cap_widget, hint_label, legend_position_row,
    page_root, section_box, slider_with_readout, grid_row,
)
from .categorical import AGGS
from .correlation import CorrelationSettings
from .statistical import NONE_SENTINEL

MAP_MODES = [
    "Scatter (Lat/Lon)",
    "Choropleth (Location Names)",
    "3D Globe (Location Names)",
    "Extruded Map (Location Names)",
    "Flow / OD Arcs",
    "Routes / Paths",
    "GeoJSON / Geometry",
]

MAP_STYLES = [
    "Local boundaries (Light)",
    "Local boundaries (Dark)",
    "Satellite imagery (online)",
]

RENDER_MODES = [
    "Density (all points)",
    "Clustered Points",
    "Hexbin Aggregation",
    "KDE Heatmap",
    "Sample 5,000",
]

PROJECTIONS = ["natural earth", "mercator", "equirectangular"]
SCOPES = [
    "world", "usa", "europe", "asia", "africa",
    "north america", "south america",
]
CLASSIFICATIONS = ["linear", "quantile", "equal", "jenks", "stddev"]
NORMALIZATIONS = [
    "none",
    "pct_total",
    "rate_per_denominator",
    "per_1k",
    "index_benchmark",
]

# Section visibility map per mode (shown if NOT listed as inapplicable).
SCATTER_ONLY_SECTIONS = ("Latitude", "Longitude", "Render")
CHOROPLETH_ONLY_SECTIONS = (
    "Projection", "Scope", "Classification", "Normalization", "Denominator",
)
FLOW_ONLY_SECTIONS = (
    "Origin", "Destination", "Origin Lat", "Origin Lon", "Dest Lat", "Dest Lon",
)
ROUTE_ONLY_SECTIONS = ("Route ID", "Time / Seq")
GEOM_ONLY_SECTIONS = ("Geometry Col", "GeoJSON File")
ADVANCED_ONLY_SECTIONS = (
    "Classification", "Normalization", "Denominator",
    "Radius / Grid", "Options",
)


def _normalize_style_name(value) -> str:
    """Normalize historic style names while preserving online imagery choice."""
    s = str(value or "").lower()
    if "satellite" in s or "imagery" in s:
        return "Satellite imagery (online)"
    if any(k in s for k in ("dark", "matter", "night", "moon")):
        return "Local boundaries (Dark)"
    return "Local boundaries (Light)"


class _GeoAliasDialog(QDialog):
    """Modal table allowing manual mapping of unmatched region names to keys."""

    def __init__(self, unresolved: list[str], existing: dict, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.setWindowTitle("Resolve Unmatched Geography")
        self.resize(520, 380)
        lay = QVBoxLayout(self)
        hint = QLabel(
            "Map unrecognized source values to canonical country ISO codes (e.g. USA, GBR), "
            "known city/Admin-1 names (e.g. Munich, Berlin), or coordinates (lat, lon e.g. 47.27, 11.40)."
        )
        hint.setWordWrap(True)
        lay.addWidget(hint)

        rows = sorted({str(v) for v in (unresolved or []) if str(v).strip()})
        for k in existing or {}:
            if k not in rows:
                rows.append(str(k))
        self._table = QTableWidget(max(1, len(rows)), 2, self)
        self._table.setHorizontalHeaderLabels(["Source Value", "Mapped Key / Name"])
        self._table.horizontalHeader().setStretchLastSection(True)
        for i, src in enumerate(rows):
            src_item = QTableWidgetItem(src)
            src_item.setFlags(src_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 0, src_item)
            self._table.setItem(i, 1, QTableWidgetItem(str((existing or {}).get(src, ""))))
        if not rows:
            src_item = QTableWidgetItem("(No unmatched values currently recorded)")
            src_item.setFlags(src_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(0, 0, src_item)
            self._table.setItem(0, 1, QTableWidgetItem(""))
        lay.addWidget(self._table)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def aliases(self) -> dict[str, str]:
        """Perform aliases."""
        out: dict[str, str] = {}
        for r in range(self._table.rowCount()):
            k_item = self._table.item(r, 0)
            v_item = self._table.item(r, 1)
            k = str(k_item.text() if k_item else "").strip()
            v = str(v_item.text() if v_item else "").strip()
            if k and v and not k.startswith("("):
                out[k] = v
        return out


class MapPlotSettings(CorrelationSettings):
    """Generate + Layout + Typography settings for the Map Plot type."""

    def _build(self):
        """Build the widget."""
        super()._build()
        self._advanced_open = False
        self._pending = {
            'map_mode': MAP_MODES[0], 'lat_col': None, 'lon_col': None,
            'swap_lat_lon': False, 'location_col': None, 'color_col': None,
            'value_col': None, 'size_col': None, 'denominator_col': None,
            'normalization': NORMALIZATIONS[0], 'classification': CLASSIFICATIONS[0],
            'classification_classes': 5, 'hex_radius': 1.5,
            'cluster_radius': 42, 'kde_radius': 24,
            'origin_col': None, 'dest_col': None,
            'origin_lat_col': None, 'origin_lon_col': None,
            'dest_lat_col': None, 'dest_lon_col': None,
            'route_id_col': None, 'time_col': None,
            'geometry_col': None, 'custom_geojson_path': '', 'geo_aliases': {},
            'agg_func': AGGS[0], 'map_style': MAP_STYLES[0],
            'marker_opacity': 0.82, 'invert_colorscale': False,
            'show_borders': True, 'render_mode': RENDER_MODES[0],
            'choropleth_projection': PROJECTIONS[0],
            'choropleth_scope': SCOPES[0],
            'hover_dim1': None, 'hover_dim2': None,
            'hover_val1': None, 'hover_val1_agg': AGGS[0],
            'hover_val2': None, 'hover_val2_agg': AGGS[0],
        }
        for attr in (
            '_combo_mode', '_combo_lat', '_combo_lon', '_combo_loc',
            '_combo_color', '_combo_value', '_combo_size', '_combo_denom',
            '_combo_norm', '_combo_classif', '_combo_agg',
            '_combo_style', '_combo_render', '_gen_opacity', '_gen_radius',
            '_combo_projection', '_combo_scope',
            '_combo_origin', '_combo_dest', '_combo_olat', '_combo_olon',
            '_combo_dlat', '_combo_dlon', '_combo_route_id', '_combo_time',
            '_combo_geom', '_le_geojson_path',
            '_combo_hdim1', '_combo_hdim2', '_combo_hval1',
            '_combo_hagg1', '_combo_hval2', '_combo_hagg2',
            '_chk_invert', '_chk_borders', '_chk_swap',
            '_btn_adv', '_btn_apply_geo', '_btn_aliases', '_lbl_geo_detect',
            '_ck_cbar', '_ck_sizeby', '_ck_legend', '_cb_legpos',
            '_ms_spin', '_mo_spin',
        ):
            if not hasattr(self, attr):
                setattr(self, attr, None)

    def _combo_section(self, title, hint, items, current, on_change):
        """Perform combo section."""
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(HINT_GAP)
        cb = QComboBox()
        cap_widget(cb, GEN_W)
        cb.addItems([str(i) for i in items])
        idx = cb.findText(str(current)) if current not in (None, '') else -1
        cb.setCurrentIndex(idx if idx >= 0 else 0)
        cb.currentTextChanged.connect(on_change)
        bl.addWidget(cb)
        bl.addStretch()
        return section_box(title, body, hint), cb

    @staticmethod
    def _clean(text):
        """Clean the widget."""
        return None if str(text or '') in ('', NONE_SENTINEL) else str(text)

    def _filtered_cols(self, role_filter: str) -> list[str]:
        """Order columns with geo-role matches first while keeping all columns usable."""
        allc = [str(c) for c in (self._all_cols or [])]
        prof = getattr(self, '_geo_profile', None) or {}
        roles = prof.get('roles') or {}
        if role_filter == 'coord':
            # Exclude Boolean columns explicitly from coordinate selectors
            valid = [c for c in allc if (roles.get(c, {}).get('reason') != 'Boolean flag')]
            preferred = [c for c in valid if roles.get(c, {}).get('role') in ('latitude', 'longitude', 'projected_x', 'projected_y')]
            rest = [c for c in valid if c not in preferred]
            return preferred + rest
        if role_filter == 'numeric':
            num = [str(c) for c in (self._num_cols or []) if c in allc]
            rest = [c for c in allc if c not in num]
            return num + rest
        return allc

    def build_generate(self):
        """Build generate."""
        self._build()
        root, rl = page_root()

        # Smart geographic detection header strip + Basic/Advanced progressive toggle
        bar = QWidget()
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(0, 0, 0, 4)
        bl.setSpacing(8)
        prof = getattr(self, '_geo_profile', None) or {}
        summary = prof.get('reason') or 'Select coordinate or geographic region fields below.'
        if prof.get('swap_recommended'):
            summary = "⚠ Lat/Lon ranges look swapped — click Auto-Fill or enable Swap Lat/Lon."
        self._lbl_geo_detect = hint_label(summary)
        bl.addWidget(self._lbl_geo_detect, 1)

        self._btn_apply_geo = QPushButton("Auto-Fill Geo")
        self._btn_apply_geo.setProperty('kind', 'ghost')
        self._btn_apply_geo.setVisible(bool(prof.get('has_geography')))
        self._btn_apply_geo.clicked.connect(self._apply_recommended_geo)
        bl.addWidget(self._btn_apply_geo)

        self._btn_aliases = QPushButton("Resolve Unmatched…")
        self._btn_aliases.setProperty('kind', 'ghost')
        self._btn_aliases.clicked.connect(self._open_alias_dialog)
        bl.addWidget(self._btn_aliases)

        self._btn_adv = QPushButton("Advanced ▾")
        self._btn_adv.setProperty('kind', 'ghost')
        self._btn_adv.setCheckable(True)
        self._btn_adv.toggled.connect(self._on_toggle_advanced)
        bl.addWidget(self._btn_adv)
        rl.addWidget(bar)

        flow = FlowGrid()
        self._gen_flow = flow
        self._gen_sections = {}

        def add(title, box):
            self._gen_sections[title] = box
            flow.add_section(box)
            return box

        box, self._combo_mode = self._combo_section(
            'Mode', 'Scatter, region, 3D, flow, or geometry',
            MAP_MODES, MAP_MODES[0], self._on_mode)
        add('Mode', box)

        allc = [str(c) for c in (self._all_cols or [])]
        coordc = self._filtered_cols('coord')
        numc = self._filtered_cols('numeric')

        for title, attr, items, handler, hint in (
            ('Latitude', '_combo_lat', coordc, self._on_lat, 'Latitude [-90, 90] or DMS'),
            ('Longitude', '_combo_lon', coordc, self._on_lon, 'Longitude [-180, 180] or DMS'),
            ('Location', '_combo_loc', allc, self._on_loc, 'Place, state, or country name'),
            ('Colour', '_combo_color', allc, self._on_color, 'Colour markers or regions by'),
            ('Value', '_combo_value', numc, self._on_value, 'Measure per marker or region'),
            ('Size', '_combo_size', numc, self._on_size, 'Bubble size measure'),
            ('Origin', '_combo_origin', allc, lambda t: self._set_pending(origin_col=self._clean(t)), 'Origin place name'),
            ('Destination', '_combo_dest', allc, lambda t: self._set_pending(dest_col=self._clean(t)), 'Destination place name'),
            ('Origin Lat', '_combo_olat', coordc, lambda t: self._set_pending(origin_lat_col=self._clean(t)), 'Origin latitude column'),
            ('Origin Lon', '_combo_olon', coordc, lambda t: self._set_pending(origin_lon_col=self._clean(t)), 'Origin longitude column'),
            ('Dest Lat', '_combo_dlat', coordc, lambda t: self._set_pending(dest_lat_col=self._clean(t)), 'Destination latitude column'),
            ('Dest Lon', '_combo_dlon', coordc, lambda t: self._set_pending(dest_lon_col=self._clean(t)), 'Destination longitude column'),
            ('Route ID', '_combo_route_id', allc, lambda t: self._set_pending(route_id_col=self._clean(t)), 'Entity or trip ID'),
            ('Time / Seq', '_combo_time', allc, lambda t: self._set_pending(time_col=self._clean(t)), 'Timestamp or sequence'),
            ('Geometry Col', '_combo_geom', allc, lambda t: self._set_pending(geometry_col=self._clean(t)), 'GeoJSON or WKT column'),
        ):
            box, cb = self._combo_section(title, hint, [NONE_SENTINEL] + items, NONE_SENTINEL, handler)
            setattr(self, attr, cb)
            add(title, box)

        # Custom GeoJSON local file picker (no external telemetry)
        gj_body = QWidget()
        gj_l = QHBoxLayout(gj_body)
        gj_l.setContentsMargins(0, 0, 0, 0)
        gj_l.setSpacing(4)
        self._le_geojson_path = QLineEdit()
        self._le_geojson_path.setPlaceholderText('Local .geojson file…')
        self._le_geojson_path.textChanged.connect(lambda t: self._set_pending(custom_geojson_path=str(t)))
        btn_gj = QPushButton('Browse')
        btn_gj.setProperty('kind', 'ghost')
        btn_gj.clicked.connect(self._browse_geojson)
        gj_l.addWidget(self._le_geojson_path, 1)
        gj_l.addWidget(btn_gj)
        add('GeoJSON File', section_box('GeoJSON File', gj_body, 'Local .geojson boundary file'))

        box, self._combo_agg = self._combo_section(
            'Aggregation', 'Combine values per place',
            AGGS, AGGS[0], self._on_agg)
        add('Aggregation', box)

        box, self._combo_style = self._combo_section(
            'Style', 'Local boundaries or satellite',
            MAP_STYLES, MAP_STYLES[0], self._on_style)
        add('Style', box)

        box, self._combo_render = self._combo_section(
            'Render', 'Density, cluster, hexbin, KDE',
            RENDER_MODES, RENDER_MODES[0], self._on_render)
        add('Render', box)

        box, self._combo_projection = self._combo_section(
            'Projection', 'Choropleth map projection',
            PROJECTIONS, PROJECTIONS[0], self._on_projection)
        add('Projection', box)

        box, self._combo_scope = self._combo_section(
            'Scope', 'Choropleth region framing',
            SCOPES, SCOPES[0], self._on_scope)
        add('Scope', box)

        box, self._combo_classif = self._combo_section(
            'Classification', 'Breaks: linear, quantile, Jenks',
            CLASSIFICATIONS, CLASSIFICATIONS[0],
            lambda t: self._set_pending(classification=str(t)))
        add('Classification', box)

        box, self._combo_norm = self._combo_section(
            'Normalization', 'Raw, % total, rate, or index',
            NORMALIZATIONS, NORMALIZATIONS[0],
            lambda t: self._set_pending(normalization=str(t)))
        add('Normalization', box)

        box, self._combo_denom = self._combo_section(
            'Denominator', 'Baseline column for rates',
            [NONE_SENTINEL] + numc, NONE_SENTINEL,
            lambda t: self._set_pending(denominator_col=self._clean(t)))
        add('Denominator', box)

        rad = slider_with_readout(0.2, 5.0, float(self._pending.get('hex_radius', 1.5)),
                                  is_int=False, step=0.1)
        self._gen_radius = rad._as_spin
        try:
            self._gen_radius.valueChanged.connect(lambda v: self._set_pending(hex_radius=float(v)))
        except Exception:
            pass
        add('Radius / Grid', section_box('Radius / Grid', rad, 'Hexbin cell size (degrees)'))

        for title, attr, handler, hint in (
            ('Hover Dim 1', '_combo_hdim1', self._on_hdim1, 'Extra column shown in each tooltip'),
            ('Hover Dim 2', '_combo_hdim2', self._on_hdim2, 'Second extra tooltip column'),
            ('Hover Value 1', '_combo_hval1', self._on_hval1, 'Measure added to each tooltip'),
            ('Agg 1', '_combo_hagg1', self._on_hagg1, 'How Hover Value 1 is combined'),
            ('Hover Value 2', '_combo_hval2', self._on_hval2, 'Second measure added to each tooltip'),
            ('Agg 2', '_combo_hagg2', self._on_hagg2, 'How Hover Value 2 is combined'),
        ):
            items = AGGS if attr in ('_combo_hagg1', '_combo_hagg2') else [NONE_SENTINEL] + allc
            dflt = AGGS[0] if attr in ('_combo_hagg1', '_combo_hagg2') else NONE_SENTINEL
            box, cb = self._combo_section(title, hint, items, dflt, handler)
            setattr(self, attr, cb)
            add(title, box)

        self._chk_invert, self._chk_borders, self._chk_swap = None, None, None
        toggles = QWidget()
        tl = QHBoxLayout(toggles)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(10)
        for title, key, dflt in (
            ('Invert', 'invert_colorscale', False),
            ('Borders', 'show_borders', True),
            ('Swap Lat/Lon', 'swap_lat_lon', False),
        ):
            cell = QWidget()
            cl = QVBoxLayout(cell)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(2)
            cb = QCheckBox(title)
            cb.setChecked(bool(self._pending.get(key, dflt)))
            cb.toggled.connect(lambda v, k=key: self._set_pending(**{k: bool(v)}))
            if key == 'show_borders':
                self._chk_borders = cb
            elif key == 'swap_lat_lon':
                self._chk_swap = cb
            else:
                self._chk_invert = cb
            cl.addWidget(cb)
            cl.addStretch()
            tl.addWidget(cell)
        add('Options', section_box('Options', toggles, 'Invert scale, borders, or swap'))

        rl.addWidget(flow)
        rl.addStretch()
        self._sync_mode_sections()
        return root

    def _on_toggle_advanced(self, checked: bool) -> None:
        """Handle the toggle advanced event."""
        self._advanced_open = bool(checked)
        if self._btn_adv is not None:
            self._btn_adv.setText("Advanced ▴" if checked else "Advanced ▾")
        self._sync_mode_sections()

    def _apply_recommended_geo(self) -> None:
        """Apply recommended geo."""
        prof = getattr(self, '_geo_profile', None) or {}
        if not prof:
            return
        updates = {}
        if prof.get('recommended_mode') in MAP_MODES:
            updates['map_mode'] = prof['recommended_mode']
        if prof.get('best_lat'):
            updates['lat_col'] = prof['best_lat']
        if prof.get('best_lon'):
            updates['lon_col'] = prof['best_lon']
        if prof.get('best_location'):
            updates['location_col'] = prof['best_location']
        if prof.get('best_geometry'):
            updates['geometry_col'] = prof['best_geometry']
        if prof.get('best_value') and not self._pending.get('value_col'):
            updates['value_col'] = prof['best_value']
        if prof.get('swap_recommended'):
            updates['swap_lat_lon'] = True
        self.prefill({**self._pending, **updates})
        self._mark_dirty(emit=True)

    def _open_alias_dialog(self) -> None:
        """Open alias dialog."""
        unresolved = list(getattr(self, '_unresolved_geo', ()) or ())
        existing = dict(self._pending.get('geo_aliases') or {})
        dlg = _GeoAliasDialog(unresolved, existing, parent=self)
        if dlg.exec() == QDialog.Accepted:
            self._set_pending(geo_aliases=dlg.aliases())

    def _browse_geojson(self) -> None:
        """Browse geojson."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Local GeoJSON File", "", "GeoJSON (*.geojson *.json);;All Files (*)"
        )
        if path and self._le_geojson_path is not None:
            self._le_geojson_path.setText(path)

    def _sync_mode_sections(self) -> None:
        """Synchronize mode sections."""
        flow = getattr(self, '_gen_flow', None)
        sections = getattr(self, '_gen_sections', None)
        if flow is None or not sections:
            return
        mode = str(self._pending.get('map_mode') or MAP_MODES[0])
        is_scatter = mode == MAP_MODES[0]
        is_choro = mode == MAP_MODES[1]
        is_3d = mode in (MAP_MODES[2], MAP_MODES[3])
        is_flow = mode == MAP_MODES[4]
        is_route = mode == MAP_MODES[5]
        is_geom = mode == MAP_MODES[6]
        is_hex = str(self._pending.get('render_mode') or '').lower().startswith('hex')
        adv = bool(getattr(self, '_advanced_open', False))

        for title, box in sections.items():
            hide = False
            if title in SCATTER_ONLY_SECTIONS:
                if title in ("Latitude", "Longitude"):
                    hide = not (is_scatter or is_route)
                else:
                    hide = not is_scatter
            elif title in CHOROPLETH_ONLY_SECTIONS:
                if title in ("Projection", "Scope"):
                    hide = not is_choro or is_3d
                else:
                    hide = not (is_choro or is_3d)
            elif title in FLOW_ONLY_SECTIONS:
                hide = not is_flow
            elif title in ROUTE_ONLY_SECTIONS:
                hide = not is_route
            elif title in GEOM_ONLY_SECTIONS:
                hide = not is_geom
            elif title == "Radius / Grid":
                hide = not (is_scatter and is_hex)
            elif title in ("Size",):
                hide = not is_scatter
            elif title in ("Location",):
                hide = is_flow or is_route
            elif title in ("Colour",):
                hide = is_flow or is_route or is_geom

            if not hide and title in ADVANCED_ONLY_SECTIONS and not adv:
                hide = True
            flow.set_section_hidden(box, hide, relayout=False)
        flow.relayout()

        if self._btn_aliases is not None:
            self._btn_aliases.setVisible(not is_flow and not is_route and not is_geom)

    def _set_pending(self, **kw):
        """Set pending."""
        self._pending.update(kw)
        self._mark_dirty(emit=True)

    def _on_mode(self, text):
        """Handle the mode event."""
        mode = str(text)
        self._set_pending(map_mode=mode)
        # When switching into a region-name mode without a Location yet, seed
        # the detected boundary column (country/state) if one is known.
        if mode in (MAP_MODES[1], MAP_MODES[2], MAP_MODES[3]) and not self._pending.get('location_col'):
            prof = getattr(self, '_geo_profile', None) or {}
            best_loc = prof.get('best_location')
            role = ((prof.get('roles') or {}).get(best_loc) or {}).get('role') if best_loc else None
            if best_loc and role in ('country', 'state_province', 'city'):
                updates = {'location_col': best_loc}
                if not self._pending.get('value_col') and prof.get('best_value'):
                    updates['value_col'] = prof['best_value']
                self.prefill({**self._pending, **updates})
        self._sync_mode_sections()

    def _on_lat(self, text):
        """Handle the lat event."""
        self._set_pending(lat_col=self._clean(text))

    def _on_lon(self, text):
        """Handle the lon event."""
        self._set_pending(lon_col=self._clean(text))

    def _on_loc(self, text):
        """Handle the loc event."""
        self._set_pending(location_col=self._clean(text))

    def _on_color(self, text):
        """Handle the color event."""
        self._set_pending(color_col=self._clean(text))

    def _on_value(self, text):
        """Handle the value event."""
        self._set_pending(value_col=self._clean(text))

    def _on_size(self, text):
        """Handle the size event."""
        self._set_pending(size_col=self._clean(text))

    def _on_agg(self, text):
        """Handle the agg event."""
        self._set_pending(agg_func=str(text))

    def _on_style(self, text):
        """Handle the style event."""
        self._set_pending(map_style=str(text))

    def _on_render(self, text):
        """Handle the render event."""
        self._set_pending(render_mode=str(text))
        self._sync_mode_sections()

    def _on_projection(self, text):
        """Handle the projection event."""
        self._set_pending(choropleth_projection=str(text))

    def _on_scope(self, text):
        """Handle the scope event."""
        self._set_pending(choropleth_scope=str(text))

    def _on_hdim1(self, text):
        """Handle the hdim1 event."""
        self._set_pending(hover_dim1=self._clean(text))

    def _on_hdim2(self, text):
        """Handle the hdim2 event."""
        self._set_pending(hover_dim2=self._clean(text))

    def _on_hval1(self, text):
        """Handle the hval1 event."""
        self._set_pending(hover_val1=self._clean(text))

    def _on_hagg1(self, text):
        """Handle the hagg1 event."""
        self._set_pending(hover_val1_agg=str(text))

    def _on_hval2(self, text):
        """Handle the hval2 event."""
        self._set_pending(hover_val2=self._clean(text))

    def _on_hagg2(self, text):
        """Handle the hagg2 event."""
        self._set_pending(hover_val2_agg=str(text))

    def collect_values(self):
        """Collect values."""
        p = self._pending
        return {k: p.get(k) for k in (
            'map_mode', 'lat_col', 'lon_col', 'swap_lat_lon',
            'location_col', 'color_col', 'value_col', 'size_col',
            'denominator_col', 'normalization', 'classification',
            'classification_classes', 'hex_radius', 'cluster_radius', 'kde_radius',
            'origin_col', 'dest_col', 'origin_lat_col', 'origin_lon_col',
            'dest_lat_col', 'dest_lon_col', 'route_id_col', 'time_col',
            'geometry_col', 'custom_geojson_path', 'geo_aliases',
            'agg_func', 'map_style', 'marker_opacity',
            'invert_colorscale', 'show_borders', 'render_mode',
            'choropleth_projection', 'choropleth_scope',
            'hover_dim1', 'hover_dim2',
            'hover_val1', 'hover_val1_agg', 'hover_val2', 'hover_val2_agg',
        )}

    def prefill(self, values):
        """Perform prefill."""
        _prev_suppress = getattr(self, '_suppress', False)
        self._suppress = True
        try:
            v = dict(values or {})
            if 'map_style' in v:
                v['map_style'] = _normalize_style_name(v['map_style'])
            p = self._pending
            for key in self.collect_values().keys():
                if key in v:
                    p[key] = v[key]
            _agg_ui = {
                "mean": "Avg", "avg": "Avg", "average": "Avg",
                "sum": "Sum", "median": "Median", "count": "Count",
                "min": "Min", "max": "Max",
            }
            for attr, key, dflt in (
                ('_combo_mode', 'map_mode', MAP_MODES[0]),
                ('_combo_lat', 'lat_col', ''),
                ('_combo_lon', 'lon_col', ''),
                ('_combo_loc', 'location_col', ''),
                ('_combo_color', 'color_col', ''),
                ('_combo_value', 'value_col', ''),
                ('_combo_size', 'size_col', ''),
                ('_combo_denom', 'denominator_col', ''),
                ('_combo_norm', 'normalization', NORMALIZATIONS[0]),
                ('_combo_classif', 'classification', CLASSIFICATIONS[0]),
                ('_combo_origin', 'origin_col', ''),
                ('_combo_dest', 'dest_col', ''),
                ('_combo_olat', 'origin_lat_col', ''),
                ('_combo_olon', 'origin_lon_col', ''),
                ('_combo_dlat', 'dest_lat_col', ''),
                ('_combo_dlon', 'dest_lon_col', ''),
                ('_combo_route_id', 'route_id_col', ''),
                ('_combo_time', 'time_col', ''),
                ('_combo_geom', 'geometry_col', ''),
                ('_combo_agg', 'agg_func', AGGS[0]),
                ('_combo_style', 'map_style', MAP_STYLES[0]),
                ('_combo_render', 'render_mode', RENDER_MODES[0]),
                ('_combo_projection', 'choropleth_projection', PROJECTIONS[0]),
                ('_combo_scope', 'choropleth_scope', SCOPES[0]),
                ('_combo_hdim1', 'hover_dim1', ''),
                ('_combo_hdim2', 'hover_dim2', ''),
                ('_combo_hval1', 'hover_val1', ''),
                ('_combo_hagg1', 'hover_val1_agg', AGGS[0]),
                ('_combo_hval2', 'hover_val2', ''),
                ('_combo_hagg2', 'hover_val2_agg', AGGS[0]),
            ):
                w = getattr(self, attr, None)
                if w is None:
                    continue
                try:
                    w.blockSignals(True)
                    want = str(p.get(key) or dflt)
                    if key in ('agg_func', 'hover_val1_agg', 'hover_val2_agg'):
                        want = _agg_ui.get(want.strip().lower(), want)
                    if want and want in [w.itemText(i) for i in range(w.count())]:
                        w.setCurrentText(want)
                    w.blockSignals(False)
                except Exception:
                    pass
            for spin_attr, key, dflt in (
                ('_gen_opacity', 'marker_opacity', 0.82),
                ('_gen_radius', 'hex_radius', 1.5),
            ):
                w = getattr(self, spin_attr, None)
                if w is not None:
                    try:
                        w.blockSignals(True)
                        w.setValue(float(p.get(key, dflt) or dflt))
                        w.blockSignals(False)
                    except Exception:
                        pass
            if self._le_geojson_path is not None:
                try:
                    self._le_geojson_path.blockSignals(True)
                    self._le_geojson_path.setText(str(p.get('custom_geojson_path') or ''))
                    self._le_geojson_path.blockSignals(False)
                except Exception:
                    pass
            for attr, key, dflt in (
                ('_chk_invert', 'invert_colorscale', False),
                ('_chk_borders', 'show_borders', True),
                ('_chk_swap', 'swap_lat_lon', False),
            ):
                cb = getattr(self, attr, None)
                if cb is not None:
                    try:
                        cb.blockSignals(True)
                        cb.setChecked(bool(p.get(key, dflt)))
                        cb.blockSignals(False)
                    except Exception:
                        pass
            self._sync_mode_sections()
        finally:
            self._suppress = _prev_suppress

    def _add_map_rows(self, root):
        """Add map rows."""
        self._ck_cbar = QCheckBox('Colorbar')
        self._ck_cbar.setChecked(bool(self._layout_opts.get("show_colorbar", True)))
        self._ck_cbar.toggled.connect(lambda v: self._set_layout(show_colorbar=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_cbar))

        self._ck_legend = QCheckBox('Show legend')
        self._ck_legend.setChecked(bool(self._layout_opts.get("show_legend", True)))
        self._ck_legend.setToolTip('Show or hide category markers legend')
        self._ck_legend.toggled.connect(lambda v: self._set_layout(show_legend=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_legend))

        leg_opts = dict(self._layout_opts or {})
        if not leg_opts.get("legend_position"):
            leg_opts["legend_position"] = "Bottom Left"
        _leg_row, self._cb_legpos = legend_position_row(
            leg_opts, self._set_layout, label='Legend position')
        self._add_option_row(root, _leg_row)

        self._ck_sizeby = QCheckBox('Size by value')
        self._ck_sizeby.setChecked(bool(self._layout_opts.get("size_by_value", False)))
        self._ck_sizeby.toggled.connect(lambda v: self._set_layout(size_by_value=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_sizeby))

        ms = slider_with_readout(2, 30, int(self._layout_opts.get("marker_size", 6)))
        self._ms_spin = ms._as_spin
        try:
            self._ms_spin.valueChanged.connect(lambda v: self._set_layout(marker_size=int(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row('Marker size', ms))

        mo = slider_with_readout(0.1, 1.0,
                                 float(self._layout_opts.get("marker_opacity", 0.8)),
                                 is_int=False, step=0.05)
        self._mo_spin = mo._as_spin
        try:
            self._mo_spin.valueChanged.connect(lambda v: self._set_layout(marker_opacity=float(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row('Marker opacity', mo))

    def build_layout(self):
        """Build layout."""
        root = super().build_layout()
        self._mask_rows(root, ("X-axis", "Y-axis"))
        if getattr(self, '_le_title', None) is not None:
            self._le_title.setPlaceholderText('Map Title')
        if getattr(self, '_le_cb', None) is not None:
            self._le_cb.setPlaceholderText('Value')
        self._add_map_rows(root)
        return root

    def prefill_layout(self, values):
        """Perform prefill layout."""
        super().prefill_layout(values)
        for attr, key, dflt in (
            ('_ck_cbar', 'show_colorbar', True),
            ('_ck_sizeby', 'size_by_value', False),
        ):
            ck = getattr(self, attr, None)
            if ck is not None:
                try:
                    ck.blockSignals(True)
                    ck.setChecked(bool(self._layout_opts.get(key, dflt)))
                    ck.blockSignals(False)
                except Exception:
                    pass
        ck_leg = getattr(self, '_ck_legend', None)
        if ck_leg is not None:
            try:
                ck_leg.blockSignals(True)
                ck_leg.setChecked(bool(self._layout_opts.get('show_legend', True)))
                ck_leg.blockSignals(False)
            except Exception:
                pass
        cb_pos = getattr(self, '_cb_legpos', None)
        if cb_pos is not None:
            try:
                cb_pos.blockSignals(True)
                want = str(self._layout_opts.get('legend_position') or 'Bottom Left')
                if want in [cb_pos.itemText(i) for i in range(cb_pos.count())]:
                    cb_pos.setCurrentText(want)
                cb_pos.blockSignals(False)
            except Exception:
                pass
        for attr, key, dflt in (('_ms_spin', 'marker_size', 6), ('_mo_spin', 'marker_opacity', 0.8)):
            sp_w = getattr(self, attr, None)
            if sp_w is not None:
                try:
                    sp_w.blockSignals(True)
                    val = self._layout_opts.get(key, dflt)
                    coerced = float(val if val is not None else dflt) if isinstance(dflt, float) else int(val if val is not None else dflt)
                    sp_w.setValue(coerced)
                    if hasattr(sp_w, '_sync_slider'):
                        sp_w._sync_slider(coerced)
                    sp_w.blockSignals(False)
                except Exception:
                    pass
