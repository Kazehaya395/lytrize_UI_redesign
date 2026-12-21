"""Virtualized Qt table renderer for native Pivot & Data Table ChartModels.

Designed for Executive Matrix and Pivot Table parity:
- Three conditional-formatting modes: ``clean`` (default Lytrize executive grid),
  ``heat`` (Lytrize luminance-safe sequential heat scale on numeric body cells
  only), and ``data_bars`` (Lytrize inline proportional horizontal bars).
- ``Show values as`` calculations: Actual Values, % of Row Total, % of Column
  Total, and % of Grand Total.
- Pinned bottom Grand Total / Overall summary row with crisp 2px top divider
  and distinct right-hand Row Total column with vertical separator.
- Interactive click-to-sort column headers keeping the Grand Total row pinned.
- Exact ``QFontMetrics`` auto-sizing so row labels and headers never clip.
- Rich custom HTML tooltips respecting Typography Options (``Tooltip text``,
  ``Tooltip size``, ``Tooltip color``) with Row, Column, Metric, and % shares.
"""

from __future__ import annotations

import html
import math
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QHeaderView,
    QLabel,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QVBoxLayout,
    QWidget,
)

# Custom model roles for delegate rendering
_DATA_BAR_RATIO_ROLE = int(Qt.ItemDataRole.UserRole) + 10
_IS_TOTAL_COL_ROLE = int(Qt.ItemDataRole.UserRole) + 11
_IS_TOTAL_ROW_ROLE = int(Qt.ItemDataRole.UserRole) + 12
_IS_INDEX_COL_ROLE = int(Qt.ItemDataRole.UserRole) + 13


def _fmt_decimals(fmt: str, decimals: Any) -> int:
    """Resolve decimal precision from explicit decimals or table_number_format."""
    if decimals not in (None, "", "auto"):
        try:
            return max(0, min(6, int(decimals)))
        except (TypeError, ValueError):
            pass
    for token, prec in ((".4f", 4), (".3f", 3), (".2f", 2), (".1f", 1), (".0f", 0)):
        if token in str(fmt or ""):
            return prec
    return 2


def _scaled_number_text(value: int | float, units: str, decimals: int, *, comma: bool = True) -> str:
    """Scale a numeric value to K/M/B/T according to the selected unit."""
    num = float(value)
    av = abs(num)
    u = str(units or "auto").strip().lower()
    divisor, suffix = 1.0, ""
    if u == "auto":
        if av >= 1e12:
            divisor, suffix = 1e12, "T"
        elif av >= 1e9:
            divisor, suffix = 1e9, "B"
        elif av >= 1e6:
            divisor, suffix = 1e6, "M"
        elif av >= 1e3:
            divisor, suffix = 1e3, "K"
    elif u == "trillions" and av >= 1e10:
        divisor, suffix = 1e12, "T"
    elif u == "billions":
        if av >= 1e12:
            divisor, suffix = 1e12, "T"
        elif av >= 1e7:
            divisor, suffix = 1e9, "B"
    elif u == "millions":
        if av >= 1e12:
            divisor, suffix = 1e12, "T"
        elif av >= 1e9:
            divisor, suffix = 1e9, "B"
        elif av >= 1e4:
            divisor, suffix = 1e6, "M"
    elif u == "thousands":
        if av >= 1e12:
            divisor, suffix = 1e12, "T"
        elif av >= 1e9:
            divisor, suffix = 1e9, "B"
        elif av >= 1e6:
            divisor, suffix = 1e6, "M"
        elif av >= 1e1:
            divisor, suffix = 1e3, "K"
    if suffix:
        scaled = num / divisor
        if abs(round(scaled, decimals)) >= 1000:
            if suffix == "K":
                scaled, suffix = scaled / 1e3, "M"
            elif suffix == "M":
                scaled, suffix = scaled / 1e3, "B"
            elif suffix == "B":
                scaled, suffix = scaled / 1e3, "T"
        spec = f",.{decimals}f" if comma else f".{decimals}f"
        return f"{format(scaled, spec)}{suffix}"
    if isinstance(value, int) and not isinstance(value, bool) and decimals == 0:
        return format(value, "," if comma else "")
    spec = f",.{decimals}f" if comma else f".{decimals}f"
    return format(num, spec)


def _compact_number_text(value: int | float) -> str:
    """Perform compact number text."""
    num = float(value)
    av = abs(num)
    if av >= 1e12:
        return f"{num / 1e12:,.2f}T"
    if av >= 1e9:
        return f"{num / 1e9:,.2f}B"
    if av >= 1e6:
        return f"{num / 1e6:,.2f}M"
    if av >= 1e3:
        return f"{num / 1e3:,.2f}K"
    if isinstance(value, int) and not isinstance(value, bool):
        return format(value, ",")
    return format(num, ",.4f")


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _number_text(value: Any, fmt: str, number_format: dict | None = None) -> str:
    """Format numeric cell values with optional K/M/B/T units; leave non-numeric text untouched."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return "—"
        nf = number_format if isinstance(number_format, dict) else {}
        units = str(nf.get("units") or "").strip().lower()
        raw_dec = nf.get("decimals")
        comma = not str(fmt or "").startswith(".")
        if units in {"auto", "thousands", "millions", "billions", "trillions"}:
            dec = _fmt_decimals(fmt, raw_dec)
            return _scaled_number_text(value, units, dec, comma=comma)
        if fmt == "compact" and units != "none":
            return _compact_number_text(value)
        if raw_dec not in (None, "", "auto"):
            dec = _fmt_decimals(fmt, raw_dec)
            spec = f",.{dec}f" if comma else f".{dec}f"
            return format(float(value), spec)
        if isinstance(value, int) and not isinstance(value, bool):
            return format(value, ",")
        patterns = {
            ",.4f": ",.4f", ",.3f": ",.3f", ",.2f": ",.2f",
            ",.1f": ",.1f", ",.0f": ",.0f",
            ".2f": ".2f", ".1f": ".1f", ".0f": ".0f",
        }
        try:
            return format(value, patterns.get(fmt, ",.2f"))
        except (ValueError, TypeError):
            return str(value)
    return str(value)


def _resolve_style_mode(display: dict) -> str:
    """Resolve table_style_mode ('clean' | 'heat' | 'data_bars'), defaulting to 'clean'."""
    raw = str((display or {}).get("table_style_mode") or "").strip().lower()
    if raw in {"clean", "heat", "data_bars"}:
        return raw
    if bool((display or {}).get("table_heat_enabled", False)):
        return "heat"
    return "clean"


def _luminance_contrast_ink(r: int, g: int, b: int) -> str:
    """Return high-contrast dark or light ink for an RGB background."""
    lum = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
    return "#0f172a" if lum > 0.56 else "#f8fafc"


def _format_pct(value: Any, denom: Any, decimals: int = 1) -> str:
    if not _is_finite_number(value) or not _is_finite_number(denom):
        return "—"
    d = float(denom)
    if abs(d) < 1e-12:
        return "0.0%"
    pct = (float(value) / d) * 100.0
    return f"{pct:.{max(0, min(3, decimals))}f}%"


def _build_cell_tooltip_html(
    *,
    row_name: str,
    col_name: str,
    value: Any,
    formatted_val: str,
    display: dict,
    is_total_row: bool = False,
    is_total_col: bool = False,
    row_sum: float | None = None,
    col_sum: float | None = None,
    grand_sum: float | None = None,
) -> str:
    """Build a rich Executive Matrix–style HTML tooltip for a table cell."""
    tip_cfg = display.get("tooltip") if isinstance(display.get("tooltip"), dict) else {}
    labels = tip_cfg.get("labels") if isinstance(tip_cfg.get("labels"), dict) else {}
    mode = str(display.get("theme_mode", "light")).lower()
    font_size = max(10, min(20, int(tip_cfg.get("font_size", 12) or 12)))
    raw_color = str(tip_cfg.get("color", "auto") or "auto").strip()
    if raw_color.lower() in {"", "auto", "none"}:
        ink = "#0f172a" if mode != "dark" else "#f8fafc"
    else:
        ink = raw_color
    muted = "#475569" if mode != "dark" else "#94a3b8"

    row_lbl = (
        str(labels.get("__row__") or labels.get("__header__") or display.get("table_row_label") or "Row").strip()
    )
    col_lbl = str(labels.get("__col__") or display.get("table_col_label") or "Column").strip()
    metric_lbl = str(labels.get("__value__") or "").strip()
    if not metric_lbl:
        # Fallback to any non-__ custom label key (e.g. legacy "Pivot Table" metric key)
        for k, v in labels.items():
            if not str(k).startswith("__") and str(v or "").strip():
                metric_lbl = str(v).strip()
                break
    if not metric_lbl:
        metric_lbl = str(display.get("table_metric_name") or "Value").strip()

    lines: list[str] = []
    if is_total_row:
        lines.append(f"<div style='font-weight:700;margin-bottom:4px'>{html.escape(row_name)} · {html.escape(col_name)}</div>")
    else:
        lines.append(
            f"<div style='font-weight:700;margin-bottom:4px'>"
            f"{html.escape(row_lbl)}: {html.escape(row_name)}</div>"
        )
        lines.append(
            f"<div style='color:{muted};margin-bottom:4px'>"
            f"{html.escape(col_lbl)}: <span style='color:{ink};font-weight:600'>{html.escape(col_name)}</span></div>"
        )

    lines.append(
        f"<div>{html.escape(metric_lbl)}: <b>{html.escape(formatted_val)}</b></div>"
    )
    if _is_finite_number(value):
        exact = format(value, ",") if isinstance(value, int) else format(float(value), ",.4f")
        if exact != formatted_val:
            lines.append(f"<div style='color:{muted};font-size:{max(9, font_size - 1)}px'>Exact: {html.escape(exact)}</div>")
        shares: list[str] = []
        if not is_total_col and row_sum is not None and abs(row_sum) > 1e-12:
            shares.append(f"Row: <b>{_format_pct(value, row_sum, 1)}</b>")
        if not is_total_row and col_sum is not None and abs(col_sum) > 1e-12:
            shares.append(f"Col: <b>{_format_pct(value, col_sum, 1)}</b>")
        if not is_total_row and not is_total_col and grand_sum is not None and abs(grand_sum) > 1e-12:
            shares.append(f"Total: <b>{_format_pct(value, grand_sum, 1)}</b>")
        if shares:
            lines.append(
                f"<div style='margin-top:4px;padding-top:4px;border-top:1px solid rgba(148,163,184,0.35);"
                f"color:{muted};font-size:{max(9, font_size - 1)}px'>{' &nbsp;·&nbsp; '.join(shares)}</div>"
            )

    return (
        f"<div style='font-family:Inter,sans-serif;font-size:{font_size}px;color:{ink};"
        f"line-height:1.45;padding:2px 4px'>{''.join(lines)}</div>"
    )


def _theme_color(value: Any, role: str, mode: str) -> str:
    """Apply theme styling to color."""
    value = str(value or "auto").strip()
    light = mode != "dark"
    defaults = {
        "font": ("#0f172a", "#f1f5f9"),
        "even": ("#ffffff", "#0f172a"),
        "odd": ("#f8fafc", "#162032"),
        "grid": ("#e2e8f0", "#1e293b"),
        "total_bg": ("#f1f5f9", "#1e293b"),
        "divider": ("#cbd5e1", "#334155"),
    }
    light_value, dark_value = defaults[role]
    legacy = {
        "font": {"#f1f5f9", "#e2e8f0"},
        "even": {"#1e293b"},
        "odd": {"#0f172a"},
    }.get(role, set())
    if value.lower() in {"", "auto", "none"} or (light and value.lower() in legacy):
        return light_value if light else dark_value
    return value


class _TableModel(QAbstractTableModel):
    def __init__(self, parent=None):
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.headers: list[str] = []
        self._raw_headers: list[str] = []
        self.rows: list[list[Any]] = []
        self._raw_rows: list[list[Any]] = []
        self.col_totals_row: list[Any] | None = None
        self._raw_col_totals: list[Any] | None = None
        self.display: dict[str, Any] = {}
        self.global_range: tuple[float, float] | None = None
        self.row_sums: list[float] = []
        self.col_sums: list[float] = []
        self.grand_sum: float = 0.0
        self.hierarchy: list[dict] = []
        self._expanded: set[int] = set()
        self._visible: list[int] = []
        self._sort_col: int = -1
        self._sort_order: Qt.SortOrder | None = None

    @property
    def is_pivot(self) -> bool:
        return bool(self.display.get("table_is_pivot"))

    @property
    def has_row_total_col(self) -> bool:
        return (
            self.is_pivot
            and bool(self.display.get("table_has_row_total", True))
            and len(self.headers) >= 3
        )

    @property
    def has_grand_total_row(self) -> bool:
        return (
            self.is_pivot
            and bool(self.display.get("table_has_col_total", True))
            and self.col_totals_row is not None
            and len(self.col_totals_row) == len(self.headers)
        )

    def _rebuild_projection(self) -> None:
        """Apply row-total visibility, grand-total row, ranges, and sums."""
        hide_row_tot = (
            self.is_pivot
            and not bool(self.display.get("table_has_row_total", True))
            and len(self._raw_headers) >= 3
        )
        if hide_row_tot:
            self.headers = list(self._raw_headers[:-1])
            self.rows = [list(r[:-1]) for r in self._raw_rows]
            self.col_totals_row = (
                list(self._raw_col_totals[:-1])
                if self._raw_col_totals and len(self._raw_col_totals) == len(self._raw_headers)
                else None
            )
        else:
            self.headers = list(self._raw_headers)
            self.rows = [list(r) for r in self._raw_rows]
            self.col_totals_row = (
                list(self._raw_col_totals)
                if self._raw_col_totals and len(self._raw_col_totals) == len(self._raw_headers)
                else None
            )

        body_end = len(self.headers) - 1 if self.has_row_total_col else len(self.headers)
        all_body_vals: list[float] = []
        self.row_sums = []
        self.col_sums = [0.0] * len(self.headers)
        for row in self.rows:
            rsum = 0.0
            for ci in range(1, body_end):
                val = row[ci] if ci < len(row) else None
                if _is_finite_number(val):
                    fv = float(val)
                    all_body_vals.append(fv)
                    rsum += fv
                    self.col_sums[ci] += fv
            self.row_sums.append(rsum)
        self.grand_sum = sum(self.row_sums)
        if all_body_vals:
            self.global_range = (float(min(all_body_vals)), float(max(all_body_vals)))
        else:
            self.global_range = None
        self._refresh_visible()

    def replace(self, model: dict) -> None:
        """Replace model data from a validated ChartModel dict."""
        self.beginResetModel()
        self._raw_headers = [str(v) for v in (model.get("data", {}).get("dimensions") or [])]
        series = model.get("data", {}).get("series") or []
        self._raw_rows = [list(row) for row in (series[0].get("values", []) if series else [])]
        self.display = dict(model.get("display") or {})
        raw_ct = self.display.get("table_col_totals")
        self._raw_col_totals = list(raw_ct) if isinstance(raw_ct, list) else None
        self.hierarchy = list(self.display.get("table_hierarchy") or [])
        self._expanded.clear()
        self._sort_col = -1
        self._sort_order = None
        self._rebuild_projection()
        self.endResetModel()

    def sort_by_column(self, column: int) -> Qt.SortOrder | None:
        """Toggle ascending/descending sort on a column, keeping Grand Total pinned."""
        if self.hierarchy or column < 0 or column >= len(self.headers):
            return None
        if self._sort_col == column:
            if self._sort_order == Qt.SortOrder.AscendingOrder:
                self._sort_order = Qt.SortOrder.DescendingOrder
            elif self._sort_order == Qt.SortOrder.DescendingOrder:
                self._sort_col = -1
                self._sort_order = None
            else:
                self._sort_order = Qt.SortOrder.AscendingOrder
        else:
            self._sort_col = column
            self._sort_order = Qt.SortOrder.AscendingOrder

        self.beginResetModel()
        self._refresh_visible()
        self.endResetModel()
        return self._sort_order

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        """Return the number of visible table rows (including pinned Grand Total)."""
        if parent.isValid():
            return 0
        return len(self._visible) + (1 if self.has_grand_total_row else 0)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        """Return the number of table columns."""
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        """Return header labels (with sort indicator) for the table model."""
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(self.headers):
            if role == Qt.ItemDataRole.DisplayRole:
                raw_label = str(self.headers[section])
                hl_map = self.display.get("table_header_labels")
                label = (
                    str(hl_map.get(raw_label) or "")
                    if isinstance(hl_map, dict)
                    else ""
                )
                if not label and section == 0:
                    tip = self.display.get("tooltip") if isinstance(self.display.get("tooltip"), dict) else {}
                    t_labels = tip.get("labels") if isinstance(tip.get("labels"), dict) else {}
                    label = str(t_labels.get("__row__") or t_labels.get("__header__") or "").strip()
                if not label:
                    label = raw_label
                if section == self._sort_col and self._sort_order is not None:
                    arrow = " ▲" if self._sort_order == Qt.SortOrder.AscendingOrder else " ▼"
                    return f"{label}{arrow}"
                return label
            if role == Qt.ItemDataRole.TextAlignmentRole:
                align_str = (
                    self.display.get("table_index_align", "left")
                    if section == 0 else self.display.get("table_data_align", "right")
                )
                align_map = {
                    "left": Qt.AlignmentFlag.AlignLeft,
                    "center": Qt.AlignmentFlag.AlignHCenter,
                    "right": Qt.AlignmentFlag.AlignRight,
                }
                return int(align_map.get(str(align_str), Qt.AlignmentFlag.AlignRight) | Qt.AlignmentFlag.AlignVCenter)
        return None

    def _formatted_cell_value(self, value: Any, row_idx: int, column: int, is_total_row: bool, is_total_col: bool) -> str:
        """Format cell value honoring Show Values As (Actual / % of Row / Col / Grand)."""
        fmt = str(self.display.get("table_number_format", ",.2f"))
        nf = self.display.get("number_format")
        show_as = str(self.display.get("table_show_values_as", "actual") or "actual").strip().lower()
        if column == 0 or not _is_finite_number(value) or show_as == "actual":
            return _number_text(value, fmt, nf)
        if show_as == "pct_row":
            if is_total_col:
                return "100.0%"
            denom = self.grand_sum if is_total_row else (self.row_sums[row_idx] if 0 <= row_idx < len(self.row_sums) else None)
            return _format_pct(value, denom, 1)
        if show_as == "pct_col":
            if is_total_row:
                return "100.0%"
            denom = self.grand_sum if is_total_col else (self.col_sums[column] if 0 <= column < len(self.col_sums) else None)
            return _format_pct(value, denom, 1)
        if show_as == "pct_grand":
            if is_total_row and is_total_col:
                return "100.0%"
            return _format_pct(value, self.grand_sum, 1)
        return _number_text(value, fmt, nf)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        """Return display, styling, tooltip, or delegate metadata for a table cell."""
        if not index.isValid():
            return None
        vis_row = index.row()
        column = index.column()
        is_total_row = self.has_grand_total_row and (vis_row == len(self._visible))
        if not is_total_row and vis_row >= len(self._visible):
            return None
        is_total_col = self.has_row_total_col and (column == len(self.headers) - 1)
        is_index_col = column == 0

        if role == _IS_TOTAL_COL_ROLE:
            return is_total_col
        if role == _IS_TOTAL_ROW_ROLE:
            return is_total_row
        if role == _IS_INDEX_COL_ROLE:
            return is_index_col

        row = -1 if is_total_row else self._visible[vis_row]
        row_data = self.col_totals_row if is_total_row else self.rows[row]
        value = row_data[column] if (row_data is not None and column < len(row_data)) else None
        mode = str(self.display.get("theme_mode", "light")).lower()
        even = _theme_color(self.display.get("table_stripe_even_color", "auto"), "even", mode)
        odd = _theme_color(self.display.get("table_stripe_odd_color", "auto"), "odd", mode)
        total_bg = _theme_color("auto", "total_bg", mode)
        base = total_bg if (is_total_row or is_total_col) else (even if vis_row % 2 == 0 else odd)
        style_mode = _resolve_style_mode(self.display)
        is_body_numeric = (
            not is_index_col
            and not is_total_col
            and not is_total_row
            and _is_finite_number(value)
        )

        if role == _DATA_BAR_RATIO_ROLE:
            if style_mode == "data_bars" and is_body_numeric and self.global_range:
                low, high = self.global_range
                base_low = min(0.0, low)
                if high > base_low:
                    return max(0.0, min(1.0, (float(value) - base_low) / (high - base_low)))
            return None

        if role == Qt.ItemDataRole.DisplayRole:
            text = self._formatted_cell_value(value, row, column, is_total_row, is_total_col)
            if is_index_col and not is_total_row and row < len(self.hierarchy):
                meta = self.hierarchy[row]
                depth = max(0, int(meta.get("depth", 0)))
                marker = ("▾ " if row in self._expanded else "▸ ") if meta.get("has_children") else "  "
                return ("  " * depth) + marker + text
            return text

        if role == Qt.ItemDataRole.ToolTipRole:
            if is_index_col and not is_total_row and row < len(self.hierarchy):
                return (
                    "Click or press Enter to collapse this group"
                    if row in self._expanded
                    else "Click or press Enter to expand this group"
                ) if self.hierarchy[row].get("has_children") else None
            if is_index_col:
                return str(value) if value is not None else None
            row_name = str(row_data[0]) if (row_data and len(row_data) > 0 and row_data[0] is not None) else ""
            col_name = self.headers[column] if 0 <= column < len(self.headers) else ""
            formatted = self._formatted_cell_value(value, row, column, is_total_row, is_total_col)
            return _build_cell_tooltip_html(
                row_name=row_name,
                col_name=col_name,
                value=value,
                formatted_val=formatted,
                display=self.display,
                is_total_row=is_total_row,
                is_total_col=is_total_col,
                row_sum=self.row_sums[row] if (not is_total_row and 0 <= row < len(self.row_sums)) else None,
                col_sum=self.col_sums[column] if (0 <= column < len(self.col_sums)) else None,
                grand_sum=self.grand_sum,
            )

        transparent_surface = (
            bool(self.display.get("table_transparent_surface"))
            or str(self.display.get("table_stripe_even_color", "")).strip().lower() == "transparent"
        )

        if role == Qt.ItemDataRole.BackgroundRole:
            if style_mode == "heat" and is_body_numeric and self.global_range:
                low, high = self.global_range
                if high > low:
                    ratio = max(0.0, min(1.0, (float(value) - low) / (high - low)))
                    # Smooth logical tint (0.08 to 0.72 alpha over surface)
                    alpha = 0.08 + ratio * 0.64
                    accent = QColor(str(self.display.get("table_heat_color", "#3b82f6")))
                    if transparent_surface:
                        return QColor(accent.red(), accent.green(), accent.blue(), round(alpha * 255))
                    surf = QColor("#0f172a" if mode == "dark" else "#ffffff")
                    return QColor(
                        round(surf.red() * (1.0 - alpha) + accent.red() * alpha),
                        round(surf.green() * (1.0 - alpha) + accent.green() * alpha),
                        round(surf.blue() * (1.0 - alpha) + accent.blue() * alpha),
                    )
            return None if (transparent_surface and not is_total_row and not is_total_col) else QColor(base)

        if role == Qt.ItemDataRole.ForegroundRole:
            font_ink = QColor(_theme_color(self.display.get("table_font_color", "auto"), "font", mode))
            if style_mode == "heat" and is_body_numeric and self.global_range:
                low, high = self.global_range
                if high > low:
                    ratio = max(0.0, min(1.0, (float(value) - low) / (high - low)))
                    alpha = 0.08 + ratio * 0.64
                    accent = QColor(str(self.display.get("table_heat_color", "#3b82f6")))
                    surf = QColor("#0f172a" if mode == "dark" else "#ffffff")
                    r = round(surf.red() * (1.0 - alpha) + accent.red() * alpha)
                    g = round(surf.green() * (1.0 - alpha) + accent.green() * alpha)
                    b = round(surf.blue() * (1.0 - alpha) + accent.blue() * alpha)
                    return QColor(_luminance_contrast_ink(r, g, b))
            return font_ink

        if role == Qt.ItemDataRole.TextAlignmentRole:
            alignment = (
                self.display.get("table_index_align", "left")
                if is_index_col else self.display.get("table_data_align", "right")
            )
            alignments = {
                "left": Qt.AlignmentFlag.AlignLeft,
                "center": Qt.AlignmentFlag.AlignHCenter,
                "right": Qt.AlignmentFlag.AlignRight,
            }
            return int(alignments.get(str(alignment), Qt.AlignmentFlag.AlignRight) | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.FontRole and (is_total_col or is_total_row or is_index_col):
            font = QFont()
            font.setFamily(str(self.display.get("table_font_family", "Inter")))
            font.setPointSize(int(self.display.get("table_font_size", 11)))
            if is_total_col or is_total_row:
                font.setBold(True)
            else:
                font.setWeight(QFont.Weight.Medium)
            return font
        return None

    def _refresh_visible(self):
        """Refresh visible row indices (with optional click-to-sort)."""
        if self.hierarchy and len(self.hierarchy) == len(self.rows):
            visible = []
            hidden_depth = None
            for row, meta in enumerate(self.hierarchy):
                depth = max(0, int(meta.get("depth", 0)))
                if hidden_depth is not None and depth > hidden_depth:
                    continue
                hidden_depth = None
                visible.append(row)
                if meta.get("has_children") and row not in self._expanded:
                    hidden_depth = depth
            self._visible = visible
            return

        indices = list(range(len(self.rows)))
        if 0 <= self._sort_col < len(self.headers) and self._sort_order is not None:
            col = self._sort_col
            reverse = self._sort_order == Qt.SortOrder.DescendingOrder

            def _sort_key(ri: int):
                v = self.rows[ri][col] if col < len(self.rows[ri]) else None
                if v is None or (isinstance(v, float) and not math.isfinite(v)):
                    return (1, 0.0, "")
                if _is_finite_number(v):
                    return (0, float(v), "")
                return (0, 0.0, str(v).lower())

            non_null = [i for i in indices if _sort_key(i)[0] == 0]
            nulls = [i for i in indices if _sort_key(i)[0] == 1]
            non_null.sort(key=_sort_key, reverse=reverse)
            indices = non_null + nulls
        self._visible = indices

    def toggle_hierarchy(self, visible_row: int) -> None:
        """Toggle hierarchy expansion on a row."""
        if not (0 <= visible_row < len(self._visible)):
            return
        row = self._visible[visible_row]
        if row >= len(self.hierarchy) or not self.hierarchy[row].get("has_children"):
            return
        self.beginResetModel()
        if row in self._expanded:
            self._expanded.remove(row)
        else:
            self._expanded.add(row)
        self._refresh_visible()
        self.endResetModel()


class _PivotCellDelegate(QStyledItemDelegate):
    """Paints Lytrize data bars, crisp totals dividers, and high-contrast hover."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._accent = QColor("#3b82f6")
        self._divider = QColor("#cbd5e1")
        self._mode = "light"

    def set_theme_tokens(self, accent: str, divider: str, mode: str) -> None:
        c = QColor(str(accent or "#3b82f6"))
        self._accent = c if c.isValid() else QColor("#3b82f6")
        d = QColor(str(divider or "#cbd5e1"))
        self._divider = d if d.isValid() else QColor("#cbd5e1")
        self._mode = str(mode or "light").lower()

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        is_hovered = bool(opt.state & QStyle.StateFlag.State_MouseOver)
        is_selected = bool(opt.state & QStyle.StateFlag.State_Selected)

        # Suppress default Qt selection/hover palette wash so cell text never
        # turns unreadable white-on-pale-lavender.
        opt.state &= ~(QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus)
        super().paint(painter, opt, index)

        painter.save()
        rect = option.rect

        # 1. Lytrize proportional inline Data Bar behind text
        bar_ratio = index.data(_DATA_BAR_RATIO_ROLE)
        if isinstance(bar_ratio, (int, float)) and bar_ratio > 0.0:
            pad_y = max(3, int(rect.height() * 0.18))
            pad_x = 6
            avail_w = max(0, rect.width() - pad_x * 2)
            bar_w = max(3.0, avail_w * float(bar_ratio))
            bar_rect = QRectF(rect.left() + pad_x, rect.top() + pad_y, bar_w, max(4, rect.height() - pad_y * 2))
            bar_color = QColor(self._accent)
            bar_color.setAlpha(68 if self._mode != "dark" else 95)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(bar_color)
            painter.drawRoundedRect(bar_rect, 3.0, 3.0)
            # Re-draw text crisply above the bar
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            fg = index.data(Qt.ItemDataRole.ForegroundRole)
            pen_color = fg if isinstance(fg, QColor) else QColor("#0f172a" if self._mode != "dark" else "#f1f5f9")
            painter.setPen(pen_color)
            painter.setFont(opt.font)
            text_rect = rect.adjusted(6, 0, -6, 0)
            painter.drawText(text_rect, int(opt.displayAlignment), str(opt.text or ""))

        # 2. High-contrast subtle hover / selection wash
        if is_selected or is_hovered:
            wash = QColor("#6366f1" if self._mode != "dark" else "#818cf8")
            wash.setAlpha(36 if is_selected else 22)
            painter.fillRect(rect, wash)

        # 3. Executive Executive Matrix structural borders (Index divider, Row Total divider, Grand Total top rule)
        if index.data(_IS_INDEX_COL_ROLE):
            painter.setPen(QPen(self._divider, 1))
            painter.drawLine(rect.right(), rect.top(), rect.right(), rect.bottom())
        if index.data(_IS_TOTAL_COL_ROLE):
            painter.setPen(QPen(self._divider, 1))
            painter.drawLine(rect.left(), rect.top(), rect.left(), rect.bottom())
        if index.data(_IS_TOTAL_ROW_ROLE):
            strong = QColor("#64748b" if self._mode != "dark" else "#475569")
            painter.setPen(QPen(strong, 2))
            painter.drawLine(rect.left(), rect.top() + 1, rect.right(), rect.top() + 1)

        painter.restore()


class NativeTableView(QWidget):
    """Scrollable table widget backed by a virtualized QAbstractTableModel."""

    def __init__(self, parent=None):
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._model = _TableModel(self)
        self._delegate = _PivotCellDelegate(self)
        self._title = QLabel()
        self._title.setWordWrap(False)
        self._table = QTableView(self)
        self._table.setModel(self._model)
        self._table.setItemDelegate(self._delegate)
        self._table.setMouseTracking(True)
        self._table.clicked.connect(
            lambda index: self._model.toggle_hierarchy(index.row())
            if index.column() == 0 else None)
        self._table.activated.connect(
            lambda index: self._model.toggle_hierarchy(index.row())
            if index.column() == 0 else None)
        self._table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        self._table.setAlternatingRowColors(False)
        self._table.setSortingEnabled(False)
        self._table.setWordWrap(False)
        self._table.setShowGrid(True)
        self._table.setHorizontalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        self._table.setVerticalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        self._table.verticalHeader().hide()
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.horizontalHeader().setStretchLastSection(False)
        self._table.horizontalHeader().setHighlightSections(False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.addWidget(self._title)
        layout.addWidget(self._table, 1)

    def _on_header_clicked(self, logical_index: int) -> None:
        self._model.sort_by_column(logical_index)
        self._table.horizontalHeader().viewport().update()

    def set_chart_model(self, model: dict) -> None:
        """Set chart model."""
        model = dict(model)
        display = dict(model.get("display") or {})
        try:
            from desktop.theme import current_mode
            display["theme_mode"] = str(display.get("theme_mode") or current_mode())
        except Exception:
            display["theme_mode"] = str(display.get("theme_mode", "light"))
        model["display"] = display
        self._chart_model = model
        self._model.replace(model)
        self._apply_styles(display, model)

    def apply_theme(self) -> None:
        """Re-theme in place after the application palette changes."""
        model = getattr(self, "_chart_model", None)
        if not model:
            return
        try:
            from desktop.theme import current_mode
            mode = str(current_mode())
        except Exception:
            mode = str((model.get("display") or {}).get("theme_mode", "light"))
        model = dict(model)
        display = dict(model.get("display") or {})
        display["theme_mode"] = mode
        model["display"] = display
        self._chart_model = model
        self._model.display = dict(display)
        self._apply_styles(display, model)
        self._model.beginResetModel()
        self._model.endResetModel()
        self._table.viewport().update()
        self._table.horizontalHeader().viewport().update()

    def _apply_styles(self, display: dict, model: dict) -> None:
        """Apply executive Executive Matrix styling and exact font-metrics sizing."""
        try:
            from desktop.theme import current_mode as _cm
            mode = str(display.get("theme_mode") or _cm()).lower()
        except Exception:
            mode = str(display.get("theme_mode", "light")).lower()
        display["theme_mode"] = mode

        self._title.setText(str(model.get("title") or "Table"))
        title_font = self._title.font()
        title_font.setFamily(str(display.get(
            "table_header_font_family", display.get("table_font_family", "Inter"))))
        title_font.setPointSize(max(8, int(display.get("title_size", 14))))
        style = str(display.get("title_font_style", "Bold")).lower()
        title_font.setBold("bold" in style)
        title_font.setItalic("italic" in style)
        title_font.setUnderline("underline" in style)
        self._title.setFont(title_font)
        title_color = str(display.get("title_color", "auto"))
        if title_color.lower() == "auto":
            title_color = _theme_color(str(display.get("text_color", "auto")), "font", mode)
        align = str(display.get("title_align", "left")).lower()
        if align == "center":
            self._title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        elif align == "right":
            self._title.setAlignment(Qt.AlignmentFlag.AlignRight)
        else:
            self._title.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._title.setStyleSheet(f"color: {title_color}; background: transparent;")

        header = self._table.horizontalHeader()
        header.setFixedHeight(int(display.get("table_header_height", 32)))
        body_font = QFont()
        body_font.setFamily(str(display.get("table_font_family", "Inter")))
        body_font.setPointSize(int(display.get("table_font_size", 11)))
        self._table.setFont(body_font)

        hdr_font = QFont()
        hdr_font.setFamily(str(display.get(
            "table_header_font_family", display.get("table_font_family", "Inter"))))
        hdr_font.setPointSize(int(display.get("table_header_font_size", 12)))
        hdr_font.setBold(True)
        header.setFont(hdr_font)

        self._table.verticalHeader().setDefaultSectionSize(
            int(display.get("table_row_height", 28)))

        header_color = str(display.get("table_header_color", "#4f46e5")).strip()
        grid_color = _theme_color("auto", "grid", mode)
        divider_color = _theme_color("auto", "divider", mode)
        self._delegate.set_theme_tokens(
            str(display.get("table_heat_color", "#3b82f6")),
            divider_color,
            mode,
        )

        if header_color.lower() in ("", "auto", "transparent", "none"):
            header_bg = "#f1f5f9" if mode != "dark" else "#1e293b"
            header_text = _theme_color(display.get("table_font_color", "auto"), "font", mode)
        else:
            header_bg = header_color
            hc = QColor(header_color)
            header_text = _luminance_contrast_ink(hc.red(), hc.green(), hc.blue()) if hc.isValid() else "#ffffff"

        show_border = bool(display.get("show_border", False))
        border_outer = "#475569" if mode != "dark" else "#94a3b8"
        table_border_css = f"2px solid {border_outer}" if show_border else "none"
        header.setStyleSheet(
            "QHeaderView { background: transparent; border: none; }"
            f"QHeaderView::section {{ background: {header_bg}; color: {header_text}; "
            f"font-weight: 700; padding: 0 10px; border: none; "
            f"border-right: 1px solid rgba(255,255,255,0.16); "
            f"border-bottom: 2px solid {divider_color}; }}"
            "QHeaderView::section:hover { opacity: 0.92; }"
        )
        self._table.setStyleSheet(
            f"QTableView {{ background: transparent; gridline-color: {grid_color}; "
            f"border: {table_border_css}; border-radius: 6px; outline: none; }}"
            "QTableView::viewport { background: transparent; }"
            "QTableView::item { padding: 0 8px; }"
            "QTableView::item:hover { background: transparent; }"
            "QTableView::item:selected { background: transparent; }"
        )

        # Exact QFontMetrics column sizing so row headers (e.g. "Lower Manhattan")
        # and numeric columns never prematurely clip with "...".
        fm_hdr = QFontMetrics(hdr_font)
        fm_body = QFontMetrics(body_font)
        bold_body = QFont(body_font)
        bold_body.setBold(True)
        fm_bold = QFontMetrics(bold_body)

        sample_rows = list(self._model.rows[:120])
        if self._model.col_totals_row:
            sample_rows.append(self._model.col_totals_row)
        num_fmt = str(display.get("table_number_format", ",.2f"))
        nf = display.get("number_format")
        for column, label in enumerate(self._model.headers):
            shown_lbl = str(self._model.headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or label)
            # Include extra room for sort arrow " ▲" in header width
            need = fm_hdr.horizontalAdvance(f"{shown_lbl} ▲") + 26
            fm_use = fm_bold if (column == 0 or column == len(self._model.headers) - 1) else fm_body
            for row in sample_rows:
                if column < len(row):
                    txt = _number_text(row[column], num_fmt, nf)
                    need = max(need, fm_use.horizontalAdvance(txt) + 28)
            min_w = 110 if column == 0 else 84
            max_w = 380 if column == 0 else 280
            self._table.setColumnWidth(column, max(min_w, min(max_w, need)))
