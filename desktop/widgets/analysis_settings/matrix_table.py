"""Pivot Table settings -- Executive Matrix & Pivot layout controls.

Why it subclasses ``MatrixHeatmapSettings``
-----------------------------------------
The two charts are the same cross-tab with a different renderer, so they take
the SAME index / columns / values / aggregation / sort inputs. Inheriting the
heatmap Generate tab verbatim means the cross-tab selection cannot drift between
the two views of one dataset, and only the Layout & Typography tabs are tailored
here.
"""
from __future__ import annotations

from PySide6.QtWidgets import QCheckBox, QComboBox, QLineEdit

from .base import cap_widget, color_swatch, grid_row, slider_with_readout
from .matrix_heatmap import MatrixHeatmapSettings

TABLE_ALIGNS = ["left", "center", "right"]
TABLE_NUM_FORMATS = [",.2f", ",.1f", ",.0f", ".2f", ".1f", ".0f"]

# Conditional formatting modes (label, internal key)
TABLE_STYLE_MODES = [
    ("Clean Grid", "clean"),
    ("Heat Scale", "heat"),
    ("Data Bars", "data_bars"),
]
_STYLE_LABEL_TO_KEY = {lbl: key for lbl, key in TABLE_STYLE_MODES}
_STYLE_KEY_TO_LABEL = {key: lbl for lbl, key in TABLE_STYLE_MODES}

# "Show Values As" calculation modes (label, internal key)
TABLE_SHOW_VALUES_MODES = [
    ("Actual Values", "actual"),
    ("% of Row Total", "pct_row"),
    ("% of Column Total", "pct_col"),
    ("% of Grand Total", "pct_grand"),
]
_VALUES_LABEL_TO_KEY = {lbl: key for lbl, key in TABLE_SHOW_VALUES_MODES}
_VALUES_KEY_TO_LABEL = {key: lbl for lbl, key in TABLE_SHOW_VALUES_MODES}


def _resolve_style_mode(layout_opts: dict) -> str:
    """Resolve table_style_mode with legacy table_heat_enabled fallback."""
    raw = str((layout_opts or {}).get("table_style_mode") or "").strip().lower()
    if raw in _STYLE_KEY_TO_LABEL:
        return raw
    if raw in _STYLE_LABEL_TO_KEY:
        return _STYLE_LABEL_TO_KEY[raw]
    # Legacy saved recipes only stored table_heat_enabled (explicit True).
    if "table_heat_enabled" in (layout_opts or {}) and bool(layout_opts.get("table_heat_enabled")):
        return "heat"
    return "clean"


class MatrixTableSettings(MatrixHeatmapSettings):
    """Generate + Layout + Typography settings for the Pivot Table type."""

    supports_row_hierarchy = True
    _mask_units = False
    _mask_decimals_for_precision = False

    def _build(self):
        """Build the widget."""
        super()._build()
        for attr in (
            "_cb_ialign", "_cb_dalign", "_cb_numfmt", "_rqh_spin",
            "_rfh_spin", "_tfs_spin", "_thfs_spin", "_sw_tfc",
            "_sw_thc", "_sw_tsec", "_sw_tsoc",
            "_cb_style_mode", "_cb_show_values_as", "_sw_heat",
            "_cb_row_totals", "_cb_col_totals",
        ):
            if not hasattr(self, attr):
                setattr(self, attr, None)

    def _add_table_rows(self, root):
        """Append table & Pivot Matrix styling controls across two balanced columns."""
        # -- Left column: Font sizes, row height, colours --------------------
        for attr, key, lo, hi, dflt, label, cast in (
            ("_tfs_spin", "table_font_size", 8, 24, 11, "Font size", int),
            ("_thfs_spin", "table_header_font_size", 8, 24, 12, "Header font", int),
            ("_rfh_spin", "table_row_height", 18, 60, 28, "Row height", int),
        ):
            sl = slider_with_readout(lo, hi, int(self._layout_opts.get(key, dflt)))
            spin = sl._as_spin
            setattr(self, attr, spin)
            try:
                spin.valueChanged.connect(
                    lambda v, k=key, c=cast: self._set_layout(**{k: c(v)}))
            except Exception:
                pass
            self._add_option_row(root, grid_row(label, sl), column_index=0)

        for attr, key, dflt, label in (
            ("_sw_tfc", "table_font_color", "auto", "Font color"),
            ("_sw_thc", "table_header_color", "#4f46e5", "Header color"),
            ("_sw_tsec", "table_stripe_even_color", "auto", "Even stripe"),
            ("_sw_tsoc", "table_stripe_odd_color", "auto", "Odd stripe"),
        ):
            sw = color_swatch(
                str(self._layout_opts.get(key, dflt)),
                lambda c, k=key: self._set_layout(**{k: c}),
            )
            setattr(self, attr, sw)
            self._add_option_row(root, grid_row(label, sw), column_index=0)

        # -- Right column: Header height, alignment, format, Matrix options
        thh = slider_with_readout(
            20, 60, int(self._layout_opts.get("table_header_height", 32)),
        )
        self._rqh_spin = thh._as_spin
        try:
            self._rqh_spin.valueChanged.connect(
                lambda v: self._set_layout(table_header_height=int(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row("Header height", thh))

        for attr, key, items, dflt, label in (
            ("_cb_ialign", "table_index_align", TABLE_ALIGNS, "left", "Index align"),
            ("_cb_dalign", "table_data_align", TABLE_ALIGNS, "right", "Data align"),
            ("_cb_numfmt", "table_number_format", TABLE_NUM_FORMATS, ",.2f", "Number format"),
        ):
            cb = QComboBox()
            cap_widget(cb, 200)
            cb.addItems(items)
            cb.setCurrentText(str(self._layout_opts.get(key, dflt)))
            cb.currentTextChanged.connect(
                lambda t, k=key: self._set_layout(**{k: t}))
            setattr(self, attr, cb)
            self._add_option_row(root, grid_row(label, cb))

        _hdr_lbl_map = self._layout_opts.get("table_header_labels")
        _hdr_lbl_txt = (
            ", ".join(f"{k}={v}" for k, v in _hdr_lbl_map.items())
            if isinstance(_hdr_lbl_map, dict)
            else str(_hdr_lbl_map or "")
        )
        self._le_hdr_labels = QLineEdit(_hdr_lbl_txt)
        cap_widget(self._le_hdr_labels, 260)
        self._le_hdr_labels.setPlaceholderText("old=new, Overall Average=Total")
        self._le_hdr_labels.setToolTip(
            "Rename table header values using comma-separated pairs:\n"
            "old=new, old2=new2 (e.g. Astoria=NYC, Overall Average=Total)"
        )
        def _on_hdr_labels_changed(raw: str) -> None:
            parsed: dict[str, str] = {}
            for chunk in str(raw or "").split(","):
                if "=" in chunk:
                    old_k, new_v = chunk.split("=", 1)
                    old_k = old_k.strip()
                    new_v = new_v.strip()
                    if old_k and new_v:
                        parsed[old_k] = new_v
            self._set_layout(table_header_labels=parsed)
        self._le_hdr_labels.textChanged.connect(_on_hdr_labels_changed)
        self._add_option_row(root, grid_row("Header labels", self._le_hdr_labels))

        # -- Cell conditional formatting mode (Clean / Heat Scale / Data Bars)
        style_cb = QComboBox()
        cap_widget(style_cb, 200)
        style_cb.addItems([lbl for lbl, _ in TABLE_STYLE_MODES])
        init_mode = _resolve_style_mode(self._layout_opts)
        style_cb.setCurrentText(_STYLE_KEY_TO_LABEL.get(init_mode, "Clean Grid"))

        def _on_style_mode(text: str) -> None:
            mode_key = _STYLE_LABEL_TO_KEY.get(str(text), "clean")
            self._set_layout(
                table_style_mode=mode_key,
                table_heat_enabled=(mode_key == "heat"),
            )
            if getattr(self, "_sw_heat", None) is not None:
                self._sw_heat.setEnabled(mode_key != "clean")

        style_cb.currentTextChanged.connect(_on_style_mode)
        self._cb_style_mode = style_cb
        self._add_option_row(root, grid_row("Cell style", style_cb))

        heat_sw = color_swatch(
            str(self._layout_opts.get("table_heat_color", "#3b82f6")),
            lambda c: self._set_layout(table_heat_color=c),
        )
        self._sw_heat = heat_sw
        heat_sw.setEnabled(init_mode != "clean")
        self._add_option_row(root, grid_row("Accent color", heat_sw))

        # -- Pivot-specific Matrix features -----------------------------------
        if self.supports_row_hierarchy:
            val_cb = QComboBox()
            cap_widget(val_cb, 200)
            val_cb.addItems([lbl for lbl, _ in TABLE_SHOW_VALUES_MODES])
            init_val_mode = str(self._layout_opts.get("table_show_values_as", "actual") or "actual").strip().lower()
            val_cb.setCurrentText(_VALUES_KEY_TO_LABEL.get(init_val_mode, "Actual Values"))

            def _on_show_values_as(text: str) -> None:
                self._set_layout(
                    table_show_values_as=_VALUES_LABEL_TO_KEY.get(str(text), "actual")
                )

            val_cb.currentTextChanged.connect(_on_show_values_as)
            self._cb_show_values_as = val_cb
            self._add_option_row(root, grid_row("Show values", val_cb))

            row_tot_cb = QCheckBox("Row totals (right)")
            row_tot_cb.setChecked(bool(self._layout_opts.get("table_show_row_totals", True)))
            row_tot_cb.toggled.connect(
                lambda checked: self._set_layout(table_show_row_totals=bool(checked))
            )
            self._cb_row_totals = row_tot_cb
            self._add_option_row(root, grid_row("Row totals", row_tot_cb))

            col_tot_cb = QCheckBox("Grand total row (bottom)")
            col_tot_cb.setChecked(bool(self._layout_opts.get("table_show_col_totals", True)))
            col_tot_cb.toggled.connect(
                lambda checked: self._set_layout(table_show_col_totals=bool(checked))
            )
            self._cb_col_totals = col_tot_cb
            self._add_option_row(root, grid_row("Grand total", col_tot_cb))

    def build_layout(self):
        """The shared Layout tab with the heatmap rows replaced by table rows."""
        root = super().build_layout()
        self._mask_rows(root, (
            "Colorscale", "CB title", "CB tick sz",
            "CB tick clr", "CB title sz", "CB title clr",
            "colorbar_position", "Colorbar position", "Colorbar pos", "Annotations", "Ann size",
            "Precision", "Ann color", "label_position",
        ))
        self._drop_empty_option_columns(root)
        self._add_table_rows(root)
        return root

    def prefill_layout(self, values):
        """Restore all table & Pivot Matrix styling controls from saved layout."""
        super().prefill_layout(values)
        opts = self._layout_opts
        for attr, key, dflt in (
            ("_tfs_spin", "table_font_size", 11),
            ("_thfs_spin", "table_header_font_size", 12),
            ("_rfh_spin", "table_row_height", 28),
            ("_rqh_spin", "table_header_height", 32),
        ):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.blockSignals(True)
                    w.setValue(int(round(float(opts.get(key, dflt)))))
                    w.blockSignals(False)
                except Exception:
                    pass
        for attr, key, dflt in (
            ("_sw_tfc", "table_font_color", "auto"),
            ("_sw_thc", "table_header_color", "#4f46e5"),
            ("_sw_tsec", "table_stripe_even_color", "auto"),
            ("_sw_tsoc", "table_stripe_odd_color", "auto"),
            ("_sw_heat", "table_heat_color", "#3b82f6"),
        ):
            sw = getattr(self, attr, None)
            if sw is not None and hasattr(sw, "_retint"):
                try:
                    sw._retint(str(opts.get(key, dflt) or dflt))
                except Exception:
                    pass
        for attr, key, dflt in (
            ("_cb_ialign", "table_index_align", "left"),
            ("_cb_dalign", "table_data_align", "right"),
            ("_cb_numfmt", "table_number_format", ",.2f"),
        ):
            cb = getattr(self, attr, None)
            if cb is not None:
                try:
                    cb.blockSignals(True)
                    want = str(opts.get(key, dflt) or dflt)
                    if cb.findText(want) >= 0:
                        cb.setCurrentText(want)
                    cb.blockSignals(False)
                except Exception:
                    pass
        style_cb = getattr(self, "_cb_style_mode", None)
        if style_cb is not None:
            try:
                mode_key = _resolve_style_mode(opts)
                style_cb.blockSignals(True)
                style_cb.setCurrentText(_STYLE_KEY_TO_LABEL.get(mode_key, "Clean Grid"))
                style_cb.blockSignals(False)
            except Exception:
                pass
        val_cb = getattr(self, "_cb_show_values_as", None)
        if val_cb is not None:
            try:
                val_key = str(opts.get("table_show_values_as", "actual") or "actual").strip().lower()
                val_cb.blockSignals(True)
                val_cb.setCurrentText(_VALUES_KEY_TO_LABEL.get(val_key, "Actual Values"))
                val_cb.blockSignals(False)
            except Exception:
                pass
        for attr, key, dflt in (
            ("_cb_row_totals", "table_show_row_totals", True),
            ("_cb_col_totals", "table_show_col_totals", True),
        ):
            ck = getattr(self, attr, None)
            if ck is not None:
                try:
                    ck.blockSignals(True)
                    ck.setChecked(bool(opts.get(key, dflt)))
                    ck.blockSignals(False)
                except Exception:
                    pass
        le_hl = getattr(self, "_le_hdr_labels", None)
        if le_hl is not None:
            raw_hl = opts.get("table_header_labels")
            txt_hl = (
                ", ".join(f"{k}={v}" for k, v in raw_hl.items())
                if isinstance(raw_hl, dict)
                else str(raw_hl or "")
            )
            le_hl.blockSignals(True)
            le_hl.setText(txt_hl)
            le_hl.blockSignals(False)

    def collect_layout(self):
        """Collect all table & Pivot Matrix styling controls."""
        opts = super().collect_layout()
        for attr, key in (
            ("_tfs_spin", "table_font_size"),
            ("_thfs_spin", "table_header_font_size"),
            ("_rfh_spin", "table_row_height"),
            ("_rqh_spin", "table_header_height"),
        ):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    opts[key] = int(w.value())
                except Exception:
                    pass
        for attr, key, dflt in (
            ("_sw_tfc", "table_font_color", "auto"),
            ("_sw_thc", "table_header_color", "#4f46e5"),
            ("_sw_tsec", "table_stripe_even_color", "auto"),
            ("_sw_tsoc", "table_stripe_odd_color", "auto"),
            ("_sw_heat", "table_heat_color", "#3b82f6"),
        ):
            sw = getattr(self, attr, None)
            if sw is not None:
                try:
                    opts[key] = str(getattr(sw, "_color_value", dflt) or dflt)
                except Exception:
                    pass
        for attr, key in (
            ("_cb_ialign", "table_index_align"),
            ("_cb_dalign", "table_data_align"),
            ("_cb_numfmt", "table_number_format"),
        ):
            cb = getattr(self, attr, None)
            if cb is not None:
                try:
                    opts[key] = str(cb.currentText() or "").strip()
                except Exception:
                    pass
        style_cb = getattr(self, "_cb_style_mode", None)
        if style_cb is not None:
            try:
                mode_key = _STYLE_LABEL_TO_KEY.get(str(style_cb.currentText()), "clean")
                opts["table_style_mode"] = mode_key
                opts["table_heat_enabled"] = (mode_key == "heat")
            except Exception:
                pass
        val_cb = getattr(self, "_cb_show_values_as", None)
        if val_cb is not None:
            try:
                opts["table_show_values_as"] = _VALUES_LABEL_TO_KEY.get(str(val_cb.currentText()), "actual")
            except Exception:
                pass
        le_hl = getattr(self, "_le_hdr_labels", None)
        if le_hl is not None:
            try:
                parsed_hl: dict[str, str] = {}
                for chunk in str(le_hl.text() or "").split(","):
                    if "=" in chunk:
                        old_k, new_v = chunk.split("=", 1)
                        old_k, new_v = old_k.strip(), new_v.strip()
                        if old_k and new_v:
                            parsed_hl[old_k] = new_v
                opts["table_header_labels"] = parsed_hl
            except Exception:
                pass
        for attr, key in (
            ("_cb_row_totals", "table_show_row_totals"),
            ("_cb_col_totals", "table_show_col_totals"),
        ):
            ck = getattr(self, attr, None)
            if ck is not None:
                try:
                    opts[key] = bool(ck.isChecked())
                except Exception:
                    pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)

    def build_typography(self):
        """Typography for Pivot / Data Tables: font, header, and rich tooltips."""
        root = super().build_typography()
        self._mask_rows(root, (
            "font_style",
            "axis_title_size", "axis_title_color", "axis_tick_size",
            "axis_tick_color", "legend_item_size", "legend_item_color",
        ))
        self._drop_empty_option_columns(root)
        return root
