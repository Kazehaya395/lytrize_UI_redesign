"""Line & Area Chart settings -- inherits StatisticalSettings layout & typography.

Supports multi-series Line charts, Area charts (palette-colored gradient or solid
fill), Stacked Area, and 100% Stacked Area charts with optional Split-By series
and Secondary Y-Axis.
"""
from __future__ import annotations

import logging

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QComboBox, QCheckBox, QLineEdit, QSpinBox, QLabel,
)

from .base import (
    hint_label, cap_widget, slider_with_readout,
    multi_select_combo, page_root, section_box, grid_row, FlowGrid,
    GEN_W, HINT_GAP,
)
from .statistical import StatisticalSettings, NONE_SENTINEL
from .categorical import AGGS
from .time_series import LINE_SHAPES

log = logging.getLogger(__name__)

AREA_MODES = ["Line", "Area", "Stacked Area", "100% Stacked Area"]
_AREA_MODE_DISPLAY = {
    "line": "Line",
    "area": "Area",
    "stacked_area": "Stacked Area",
    "stacked area": "Stacked Area",
    "stacked_area_100": "100% Stacked Area",
    "100% stacked area": "100% Stacked Area",
}
LINE_STYLES = ["solid", "dashed", "dotted"]
SORTS = ["Category (A-Z)", "Category (Z-A)", "Value (Desc)", "Value (Asc)"]


class LineAreaSettings(StatisticalSettings):
    """Generate + Layout + Typography settings for Line & Area Chart."""

    def _build(self):
        """Build the widget."""
        super()._build()
        self._pending = {
            "x": None,
            "y": [],
            "color_col": NONE_SENTINEL,
            "area_mode": AREA_MODES[0],
            "agg": AGGS[0],
            "sort_by": SORTS[0],
            "top_n": 0,
            "dual_y": [],
            "dual_y_agg": AGGS[0],
            "palette": None,
        }
        self._layout_opts.setdefault("show_value_labels", False)
        self._layout_opts.setdefault("area_mode", AREA_MODES[0])
        self._layout_opts.setdefault("area_opacity", 0.30)
        self._layout_opts.setdefault("area_gradient", True)
        self._layout_opts.setdefault("line_shape", "linear")
        self._layout_opts.setdefault("line_width", 2)
        self._layout_opts.setdefault("line_style", "solid")
        self._layout_opts.setdefault("show_markers", True)
        self._layout_opts.setdefault("marker_size", 6)
        self._layout_opts.setdefault("connect_nulls", False)
        for attr in (
            "_combo_x", "_combo_metrics", "_combo_color", "_combo_area_mode",
            "_combo_agg", "_combo_sort", "_spin_topn", "_combo_dual",
            "_combo_dualagg", "_combo_palette", "_lbl_split_hint",
            "_le_y2", "_cb_area_mode", "_aop_spin", "_ck_agrad",
            "_cb_lshape", "_lw_spin", "_cb_lstyle", "_ck_markers",
            "_ms_spin", "_ck_cnulls",
        ):
            if not hasattr(self, attr):
                setattr(self, attr, None)

    # -- Generate ----------------------------------------------------------

    def _combo_section(self, title, hint, items, current, on_change):
        """Perform combo section."""
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(HINT_GAP)
        cb = QComboBox()
        cap_widget(cb, GEN_W)
        cb.addItems([str(i) for i in items])
        if "palette" in str(title or "").lower():
            from desktop.widgets.analysis_settings.base import apply_palette_swatches
            apply_palette_swatches(cb)
        idx = cb.findText(str(current)) if current not in (None, "") else -1
        cb.setCurrentIndex(idx if idx >= 0 else 0)
        cb.currentTextChanged.connect(on_change)
        bl.addWidget(cb)
        bl.addStretch()
        return section_box(title, body, hint), cb

    def _x_column_pool(self) -> list[str]:
        """Perform x column pool."""
        pool: list[str] = []
        for src in (self._dt_cols or [], self._group_cols or [], self._num_cols or []):
            for c in src:
                if c not in pool:
                    pool.append(c)
        return pool

    def build_generate(self):
        """Build generate."""
        self._build()
        root, rl = page_root()
        rl.addWidget(hint_label(
            "Adjust options below. All selections are live — no submit needed until Generate."
        ))
        flow = FlowGrid()

        x_cols = self._x_column_pool()
        box, self._combo_x = self._combo_section(
            "X-Axis", "Category, date, or ordered column for the x axis",
            x_cols if x_cols else [""], x_cols[0] if x_cols else "", self._on_x,
        )
        flow.add_section(box)

        nums = list(self._num_cols or [])
        mbody = QWidget()
        ml = QVBoxLayout(mbody)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(HINT_GAP)
        self._combo_metrics = multi_select_combo(nums)
        cap_widget(self._combo_metrics, GEN_W)
        default_y = list(self._pending.get("y") or (nums[:1] if nums else []))
        try:
            self._combo_metrics.set_selection(default_y)
        except Exception:
            pass
        try:
            self._combo_metrics.selection_changed.connect(self._on_metrics)
        except Exception:
            pass
        ml.addWidget(self._combo_metrics)
        ml.addStretch()
        flow.add_section(section_box("Metrics", mbody, "One or more numeric columns"))

        groups = list(self._group_cols or [])
        box, self._combo_color = self._combo_section(
            "Split by (Series)", "Optional category to draw one line/area per group",
            [NONE_SENTINEL] + groups, NONE_SENTINEL, self._on_color_col,
        )
        self._lbl_split_hint = hint_label("Split by pivots on the first selected metric.")
        self._lbl_split_hint.setVisible(False)
        try:
            box.layout().addWidget(self._lbl_split_hint)
        except Exception:
            pass
        flow.add_section(box)

        self._pending.setdefault("area_mode", self._layout_opts.get("area_mode") or AREA_MODES[0])

        box, self._combo_agg = self._combo_section(
            "Aggregation", "How to combine values at each X point",
            AGGS, AGGS[0], self._on_agg,
        )
        flow.add_section(box)

        box, self._combo_sort = self._combo_section(
            "Sort by", "Order X-axis points by category or value",
            SORTS, SORTS[0], self._on_sort,
        )
        flow.add_section(box)

        tbox = QWidget()
        tl = QVBoxLayout(tbox)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(HINT_GAP)
        self._spin_topn = QSpinBox()
        cap_widget(self._spin_topn, GEN_W)
        self._spin_topn.setRange(0, 500)
        self._spin_topn.setSpecialValueText("All")
        self._spin_topn.setValue(int(self._pending.get("top_n", 0) or 0))
        self._spin_topn.valueChanged.connect(self._on_topn)
        tl.addWidget(self._spin_topn)
        tl.addStretch()
        flow.add_section(section_box("Top N", tbox, "0 = show all X points"))

        dbody = QWidget()
        dl = QVBoxLayout(dbody)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(HINT_GAP)
        self._combo_dual = multi_select_combo(nums)
        cap_widget(self._combo_dual, GEN_W)
        default_dual = list(self._pending.get("dual_y") or [])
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
        flow.add_section(section_box(
            "Secondary Y-Axis", dbody,
            "Optional metrics on the right Y-axis (empty = disabled)",
        ))

        box, self._combo_dualagg = self._combo_section(
            "Secondary Agg", "Aggregation for the secondary axis",
            AGGS, AGGS[0], self._on_dual_agg,
        )
        flow.add_section(box)

        self._pending.setdefault("palette", self._layout_opts.get("palette") or "Auto (Theme)")

        rl.addWidget(flow)
        rl.addStretch()
        self._sync_pending()
        return root

    def _sync_pending(self):
        """Synchronize pending."""
        try:
            self._on_x(self._combo_x.currentText())
            if self._combo_metrics is not None:
                self._pending["y"] = list(self._combo_metrics.current_selected())
            self._on_color_col(self._combo_color.currentText())
            self._on_agg(self._combo_agg.currentText())
            self._on_sort(self._combo_sort.currentText())
            self._on_topn(self._spin_topn.value())
            if self._combo_dual is not None:
                self._pending["dual_y"] = list(self._combo_dual.current_selected())
            self._on_dual_agg(self._combo_dualagg.currentText())
            self._update_split_hint()
        except Exception:
            log.exception("Failed to sync pending line/area settings")

    @staticmethod
    def _norm_cols(raw) -> list[str]:
        if raw in (None, "", NONE_SENTINEL):
            return []
        if isinstance(raw, str):
            return [raw] if raw not in ("", NONE_SENTINEL) else []
        return [str(c) for c in raw if c not in (None, "", NONE_SENTINEL)]

    def _update_split_hint(self):
        lbl = getattr(self, "_lbl_split_hint", None)
        if lbl is None:
            return
        has_split = self._pending.get("color_col") not in (None, "", NONE_SENTINEL)
        multi_y = len(self._pending.get("y") or []) > 1
        try:
            lbl.setVisible(bool(has_split and multi_y))
        except Exception:
            pass

    # -- Generate handlers -------------------------------------------------

    def _on_x(self, text):
        """Handle the x event."""
        self._pending["x"] = str(text) if text else None
        self._mark_dirty(emit=True)

    def _on_metrics(self, cols):
        """Handle the metrics event."""
        self._pending["y"] = self._norm_cols(cols)
        self._update_split_hint()
        self._mark_dirty(emit=True)

    def _on_color_col(self, text):
        """Handle the color col event."""
        self._pending["color_col"] = NONE_SENTINEL if not text else str(text)
        self._update_split_hint()
        self._mark_dirty(emit=True)

    def _on_gen_area_mode(self, text):
        """Handle the gen area mode event."""
        mode = _AREA_MODE_DISPLAY.get(str(text or "").strip().lower(), str(text or AREA_MODES[0]))
        self._pending["area_mode"] = mode
        self._layout_opts["area_mode"] = mode
        w = getattr(self, "_cb_area_mode", None)
        if w is not None and w.currentText() != mode:
            try:
                w.blockSignals(True)
                w.setCurrentText(mode)
                w.blockSignals(False)
            except Exception:
                pass
        self._mark_dirty(emit=True)

    def _on_layout_area_mode(self, text):
        """Handle the layout area mode event."""
        mode = _AREA_MODE_DISPLAY.get(str(text or "").strip().lower(), str(text or AREA_MODES[0]))
        self._pending["area_mode"] = mode
        w = getattr(self, "_combo_area_mode", None)
        if w is not None and w.currentText() != mode:
            try:
                w.blockSignals(True)
                w.setCurrentText(mode)
                w.blockSignals(False)
            except Exception:
                pass
        self._set_layout(discrete=True, area_mode=mode)

    def _on_agg(self, text):
        """Handle the agg event."""
        self._pending["agg"] = str(text)
        self._mark_dirty(emit=True)

    def _on_sort(self, text):
        """Handle the sort event."""
        self._pending["sort_by"] = str(text)
        self._mark_dirty(emit=True)

    def _on_topn(self, val):
        """Handle the topn event."""
        self._pending["top_n"] = int(val)
        self._mark_dirty(emit=True)

    def _on_dual(self, cols):
        """Handle the dual event."""
        self._pending["dual_y"] = self._norm_cols(cols)
        self._mark_dirty(emit=True)

    def _on_dual_agg(self, text):
        """Handle the dual agg event."""
        self._pending["dual_y_agg"] = str(text)
        self._mark_dirty(emit=True)

    def _on_palette(self, text):
        """Handle the palette event."""
        self._pending["palette"] = str(text)
        self._layout_opts["palette"] = str(text)
        self._sync_layout_palette_widget(str(text))
        self._mark_dirty(emit=True)

    def collect_values(self):
        """Collect values."""
        p = self._pending
        return {
            "x": p.get("x"),
            "y": list(p.get("y") or []),
            "color_col": p.get("color_col", NONE_SENTINEL),
            "area_mode": p.get("area_mode", AREA_MODES[0]),
            "agg": p.get("agg", AGGS[0]),
            "sort_by": p.get("sort_by", SORTS[0]),
            "top_n": int(p.get("top_n", 0) or 0),
            "dual_y": self._norm_cols(p.get("dual_y")),
            "dual_y_cols": self._norm_cols(p.get("dual_y")),
            "dual_y_agg": p.get("dual_y_agg", AGGS[0]),
            "palette": p.get("palette"),
        }

    def prefill(self, values):
        """Perform prefill."""
        _prev_suppress = getattr(self, '_suppress', False)
        self._suppress = True
        try:
            v = values or {}
            p = self._pending
            raw_x = v.get("x", v.get("x_cols", ""))
            if isinstance(raw_x, (list, tuple)):
                raw_x = raw_x[0] if raw_x else ""
            p["x"] = raw_x or None

            raw_y = v.get("y", v.get("y_cols", []))
            if isinstance(raw_y, str):
                raw_y = [raw_y] if raw_y else []
            p["y"] = list(raw_y or [])

            p["color_col"] = str(v.get("color_col") or NONE_SENTINEL)
            raw_mode = str(v.get("area_mode") or AREA_MODES[0]).strip().lower()
            p["area_mode"] = _AREA_MODE_DISPLAY.get(raw_mode, AREA_MODES[0])
            p["agg"] = str(v.get("agg") or AGGS[0])
            p["sort_by"] = str(v.get("sort_by", v.get("sort")) or SORTS[0])
            try:
                p["top_n"] = max(0, int(v.get("top_n", 0) or 0))
            except (TypeError, ValueError):
                p["top_n"] = 0
            raw_dual = v.get("dual_y_cols", v.get("dual_y", v.get("dual_y_col", [])))
            p["dual_y"] = self._norm_cols(raw_dual)
            p["dual_y_agg"] = str(v.get("dual_y_agg") or AGGS[0])
            p["palette"] = v.get("palette") or ""

            for attr, key, dflt in (
                ("_combo_x", "x", ""),
                ("_combo_color", "color_col", NONE_SENTINEL),
                ("_combo_area_mode", "area_mode", AREA_MODES[0]),
                ("_combo_agg", "agg", AGGS[0]),
                ("_combo_sort", "sort_by", SORTS[0]),
                ("_combo_dualagg", "dual_y_agg", AGGS[0]),
                ("_combo_palette", "palette", ""),
            ):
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

            for attr, key in (("_combo_metrics", "y"), ("_combo_dual", "dual_y")):
                w = getattr(self, attr, None)
                if w is None:
                    continue
                try:
                    w.blockSignals(True)
                    w.set_selection(list(p.get(key) or []))
                    w.blockSignals(False)
                except Exception:
                    pass
            self._update_split_hint()

            if self._spin_topn is not None:
                try:
                    self._spin_topn.blockSignals(True)
                    self._spin_topn.setValue(int(p.get("top_n", 0)))
                    self._spin_topn.blockSignals(False)
                except Exception:
                    pass

            self._sync_layout_palette_widget(p.get("palette"))
        finally:
            self._suppress = _prev_suppress

    # -- Layout ------------------------------------------------------------

    def build_layout(self):
        """Build layout."""
        root = super().build_layout()
        self._mask_rows(root, ("bar_mode", "bar_gap", "bar_opacity"))

        # Add Y-axis (right) directly below Y-axis (left), matching CategoricalSettings.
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

        # -- Line & Area specific controls in the right option column ------
        self._cb_area_mode = QComboBox()
        cap_widget(self._cb_area_mode, 200)
        self._cb_area_mode.addItems(AREA_MODES)
        cur_mode = _AREA_MODE_DISPLAY.get(
            str(self._layout_opts.get("area_mode", AREA_MODES[0])).strip().lower(),
            AREA_MODES[0],
        )
        self._cb_area_mode.setCurrentText(cur_mode)
        self._cb_area_mode.setToolTip("Switch live between Line, Area, Stacked Area, and 100% Stacked Area")
        self._cb_area_mode.currentTextChanged.connect(self._on_layout_area_mode)
        self._add_option_row(root, grid_row("Chart mode", self._cb_area_mode))

        aop = slider_with_readout(0.05, 1.0, float(self._layout_opts.get("area_opacity", 0.30)), is_int=False, step=0.05)
        self._aop_spin = aop._as_spin
        try:
            self._aop_spin.valueChanged.connect(lambda v: self._set_layout(area_opacity=float(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row("Area opacity", aop))

        self._ck_agrad = QCheckBox("Gradient fill")
        self._ck_agrad.setChecked(bool(self._layout_opts.get("area_gradient", True)))
        self._ck_agrad.setToolTip("Fade the area fill from the palette colour to transparent")
        self._ck_agrad.toggled.connect(lambda v: self._set_layout(discrete=True, area_gradient=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_agrad))

        self._cb_lshape = QComboBox()
        cap_widget(self._cb_lshape, 200)
        self._cb_lshape.addItems(LINE_SHAPES)
        self._cb_lshape.setCurrentText(str(self._layout_opts.get("line_shape", "linear")))
        self._cb_lshape.currentTextChanged.connect(lambda t: self._set_layout(discrete=True, line_shape=t))
        self._add_option_row(root, grid_row("Line shape", self._cb_lshape))

        lw = slider_with_readout(1, 10, int(self._layout_opts.get("line_width", 2)))
        self._lw_spin = lw._as_spin
        try:
            self._lw_spin.valueChanged.connect(lambda v: self._set_layout(line_width=int(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row("Line width", lw))

        self._cb_lstyle = QComboBox()
        cap_widget(self._cb_lstyle, 200)
        self._cb_lstyle.addItems(LINE_STYLES)
        self._cb_lstyle.setCurrentText(str(self._layout_opts.get("line_style", "solid")))
        self._cb_lstyle.currentTextChanged.connect(lambda t: self._set_layout(discrete=True, line_style=t))
        self._add_option_row(root, grid_row("Line style", self._cb_lstyle))

        self._ck_markers = QCheckBox("Markers")
        self._ck_markers.setChecked(bool(self._layout_opts.get("show_markers", True)))
        self._ck_markers.toggled.connect(self._on_markers_toggled)
        self._add_option_row(root, self._check_row(self._ck_markers))

        ms = slider_with_readout(2, 16, int(self._layout_opts.get("marker_size", 6)))
        self._ms_spin = ms._as_spin
        try:
            self._ms_spin.valueChanged.connect(lambda v: self._set_layout(marker_size=int(v)))
        except Exception:
            pass
        self._add_option_row(root, grid_row("Marker size", ms))

        self._ck_cnulls = QCheckBox("Connect nulls")
        self._ck_cnulls.setChecked(bool(self._layout_opts.get("connect_nulls", False)))
        self._ck_cnulls.setToolTip("Draw continuous lines across missing data points")
        self._ck_cnulls.toggled.connect(lambda v: self._set_layout(discrete=True, connect_nulls=bool(v)))
        self._add_option_row(root, self._check_row(self._ck_cnulls))
        self._sync_line_area_controls()

        return root

    def _sync_line_area_controls(self):
        """Sync mode-dependent Area, Marker, and Secondary Y-Axis controls."""
        mode = str(self._layout_opts.get("area_mode") or AREA_MODES[0]).strip().lower()
        is_area = mode != "line"
        for attr in ("_aop_spin", "_ck_agrad"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.setEnabled(is_area)
                except RuntimeError:
                    pass
        mk = getattr(self, "_ck_markers", None)
        ms = getattr(self, "_ms_spin", None)
        if mk is not None and ms is not None:
            try:
                ms.setEnabled(bool(mk.isChecked()))
            except RuntimeError:
                pass
        has_dual = bool(self._pending.get("dual_y"))
        for attr in ("_combo_dualagg", "_le_y2"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.setEnabled(has_dual)
                except RuntimeError:
                    pass

    def _on_markers_toggled(self, v: bool):
        self._set_layout(discrete=True, show_markers=bool(v))
        self._sync_line_area_controls()

    def prefill_layout(self, opts):
        """Perform prefill layout."""
        super().prefill_layout(opts)
        d = dict(opts or {})
        mode = _AREA_MODE_DISPLAY.get(
            str(d.get("area_mode", AREA_MODES[0])).strip().lower(),
            AREA_MODES[0],
        )
        self._layout_opts["area_mode"] = mode
        if self._cb_area_mode is not None:
            try:
                self._cb_area_mode.blockSignals(True)
                self._cb_area_mode.setCurrentText(mode)
                self._cb_area_mode.blockSignals(False)
            except Exception:
                pass
        if self._aop_spin is not None:
            try:
                self._aop_spin.blockSignals(True)
                self._aop_spin.setValue(float(d.get("area_opacity", 0.30)))
                self._aop_spin.blockSignals(False)
            except Exception:
                pass
        if self._ck_agrad is not None:
            try:
                self._ck_agrad.blockSignals(True)
                self._ck_agrad.setChecked(bool(d.get("area_gradient", True)))
                self._ck_agrad.blockSignals(False)
            except Exception:
                pass
        if self._cb_lstyle is not None:
            try:
                self._cb_lstyle.blockSignals(True)
                self._cb_lstyle.setCurrentText(str(d.get("line_style", "solid")))
                self._cb_lstyle.blockSignals(False)
            except Exception:
                pass
        if self._ck_cnulls is not None:
            try:
                self._ck_cnulls.blockSignals(True)
                self._ck_cnulls.setChecked(bool(d.get("connect_nulls", False)))
                self._ck_cnulls.blockSignals(False)
            except Exception:
                pass

    def collect_layout(self):
        """Collect layout."""
        opts = super().collect_layout()
        if self._cb_area_mode is not None:
            try:
                opts["area_mode"] = str(self._cb_area_mode.currentText() or AREA_MODES[0])
            except Exception:
                pass
        if self._aop_spin is not None:
            try:
                opts["area_opacity"] = float(self._aop_spin.value())
            except Exception:
                pass
        if self._ck_agrad is not None:
            try:
                opts["area_gradient"] = bool(self._ck_agrad.isChecked())
            except Exception:
                pass
        if self._cb_lstyle is not None:
            try:
                opts["line_style"] = str(self._cb_lstyle.currentText() or "solid")
            except Exception:
                pass
        if self._ck_cnulls is not None:
            try:
                opts["connect_nulls"] = bool(self._ck_cnulls.isChecked())
            except Exception:
                pass
        self._layout_opts.update(opts)
        return dict(self._layout_opts)
