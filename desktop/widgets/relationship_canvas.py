"""desktop/widgets/relationship_canvas.py -- Power BI-style Interactive Star Schema Canvas.

Renders logical tables as draggable rounded cards connected by curved cubic
Bezier relationship lines displaying join keys, ``1`` / ``*`` endpoint badges,
and filter direction. Supports:
  - Dragging a column row from one table card onto another table's column to
    create a relationship directly on the canvas (Power BI Model View UX).
  - Dragging table headers to reposition cards.
  - Right-click context menus on tables (toggle FACT/DIM, set primary, create
    link, delete table) and on relationship lines (toggle active, delete).
  - Automatic Light / Dark theme adaptation.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Set, Tuple

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
    QMenu,
)


def _is_dark_theme() -> bool:
    """Return True when the active Lytrize desktop theme is dark."""
    try:
        from desktop.theme import current_mode
        return str(current_mode() or "light").strip().lower() == "dark"
    except Exception:
        return False


def _canvas_palette(dark: Optional[bool] = None) -> dict[str, str]:
    """Return theme-aware colours for the Relationship Model canvas, cards, and edges."""
    is_dark = _is_dark_theme() if dark is None else bool(dark)
    if is_dark:
        return {
            "canvas_bg": "#131824",
            "canvas_border": "rgba(148,163,184,0.28)",
            "card_border": "#384259",
            "card_border_sel": "#818cf8",
            "fact_hdr_bg": "#4f46e5",
            "fact_hdr_fg": "#ffffff",
            "fact_pill_bg": "#ffffff",
            "fact_pill_alpha": "42",
            "dim_hdr_bg": "#0d9488",
            "dim_hdr_fg": "#ffffff",
            "dim_pill_bg": "#ffffff",
            "dim_pill_alpha": "42",
            "hdr_divider": "#384259",
            "col_fg": "#cbd5e1",
            "col_hover_bg": "rgba(129,140,248,0.18)",
            "col_drop_bg": "rgba(16,185,129,0.28)",
            "key_dot": "#818cf8",
            "more_fg": "#94a3b8",
            "edge_active": "#818cf8",
            "edge_selected": "#f59e0b",
            "edge_fanout": "#ef4444",
            "edge_inactive": "#64748b",
            "pill_bg": "#0f172a",
            "pill_fg": "#f8fafc",
        }
    return {
        "canvas_bg": "#f4f6fb",
        "canvas_border": "rgba(100,116,139,0.28)",
        "card_border": "#cbd5e1",
        "card_border_sel": "#4f46e5",
        "fact_hdr_bg": "#e0e7ff",
        "fact_hdr_fg": "#312e81",
        "fact_pill_bg": "#4f46e5",
        "fact_pill_alpha": "34",
        "dim_hdr_bg": "#ccfbf1",
        "dim_hdr_fg": "#115e59",
        "dim_pill_bg": "#0d9488",
        "dim_pill_alpha": "34",
        "hdr_divider": "#cbd5e1",
        "col_fg": "#1e293b",
        "col_hover_bg": "rgba(79,70,229,0.10)",
        "col_drop_bg": "rgba(13,148,136,0.20)",
        "key_dot": "#4f46e5",
        "more_fg": "#64748b",
        "edge_active": "#4f46e5",
        "edge_selected": "#d97706",
        "edge_fanout": "#dc2626",
        "edge_inactive": "#94a3b8",
        "pill_bg": "#ffffff",
        "pill_fg": "#0f172a",
    }


def _card_endpoints(cardinality: str) -> Tuple[str, str]:
    """Return Power BI endpoint markers ``(from_marker, to_marker)`` for a cardinality code."""
    c = str(cardinality or "N:1").strip().upper()
    if c in ("N:1", "MANY_TO_ONE"):
        return ("*", "1")
    if c in ("1:N", "ONE_TO_MANY"):
        return ("1", "*")
    if c in ("1:1", "ONE_TO_ONE"):
        return ("1", "1")
    return ("*", "*")


class _TableNode(QGraphicsObject):
    """Draggable card representing one logical table in the Star Schema."""

    moved = Signal()

    WIDTH = 198.0
    HEADER_H = 30.0
    ROW_H = 20.0

    def __init__(
        self,
        name: str,
        role: str,
        columns: List[str],
        *,
        is_default: bool = False,
        key_columns: Optional[Set[str]] = None,
        canvas: Optional["RelationshipCanvas"] = None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__()
        self.name = name
        self.role = role if role in ("fact", "dim") else "fact"
        self.columns = list(columns or [])
        self.is_default = bool(is_default)
        self.key_columns: Set[str] = set(key_columns or ())
        self._canvas = canvas
        self._expanded: bool = False
        self._hover_toggle: bool = False
        self._hover_col_idx: int = -1
        self._drop_col_idx: int = -1
        self._toggle_rect: Optional[QRectF] = None
        self._col_rects: List[Tuple[str, QRectF]] = []
        self._preview_cols: List[str] = []
        self._height: float = 82.0
        self._recompute_layout()

        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self.setZValue(2.0)

    def _ordered_columns(self) -> List[str]:
        """Pin linked key columns first, then date columns, then remaining columns."""
        try:
            from services.relationship_model import _is_date_col_name
        except Exception:
            _is_date_col_name = lambda c: "date" in str(c).lower()
        keys = [c for c in self.columns if c in self.key_columns]
        dates = [c for c in self.columns if c not in self.key_columns and _is_date_col_name(c)]
        date_set = set(dates)
        rest = [c for c in self.columns if c not in self.key_columns and c not in date_set]
        return keys + dates + rest

    def _recompute_layout(self) -> None:
        """Compute visible column slice, row hit-rects, card height, and expand toggle rect."""
        ordered = self._ordered_columns()
        self._preview_cols = ordered if self._expanded else ordered[:5]
        has_toggle = len(self.columns) > 5
        extra = 1 if has_toggle else 0
        self._height = max(82.0, self.HEADER_H + 14.0 + (len(self._preview_cols) + extra) * self.ROW_H)
        self._col_rects = []
        y = self.HEADER_H + 6.0
        for col in self._preview_cols:
            self._col_rects.append((col, QRectF(4.0, y, self.WIDTH - 8.0, self.ROW_H)))
            y += self.ROW_H
        if has_toggle:
            self._toggle_rect = QRectF(8.0, y, self.WIDTH - 16.0, self.ROW_H)
        else:
            self._toggle_rect = None

    def set_expanded(self, expanded: bool) -> None:
        """Expand or collapse the card's column list and re-anchor connected edges."""
        new_state = bool(expanded) and (len(self.columns) > 5)
        if new_state == self._expanded:
            return
        self.prepareGeometryChange()
        self._expanded = new_state
        self._recompute_layout()
        self.update()
        self.moved.emit()
        sc = self.scene()
        if sc is not None:
            sc.setSceneRect(sc.itemsBoundingRect().adjusted(-60, -60, 60, 60))

    def column_at_local(self, pos: QPointF) -> Optional[Tuple[int, str]]:
        """Return ``(row_idx, column_name)`` if *pos* falls on a visible column row."""
        for idx, (col, rect) in enumerate(self._col_rects):
            if rect.contains(pos):
                return idx, col
        return None

    def set_drop_highlight(self, idx: int) -> None:
        """Highlight target column index during an active column-to-column drag."""
        if self._drop_col_idx != idx:
            self._drop_col_idx = idx
            self.update()

    def col_anchor_scene(self, col_name: str, side: str = "right") -> QPointF:
        """Return the scene anchor point aligned with *col_name* if visible, else card midpoint."""
        x = self.WIDTH if side == "right" else 0.0
        for col, rect in self._col_rects:
            if col == col_name:
                return self.scenePos() + QPointF(x, rect.center().y())
        return self.scenePos() + QPointF(x, self._height * 0.5)

    def hoverMoveEvent(self, event) -> None:
        """Update hover cursor and column highlight for drag-to-link discovery."""
        pos = event.pos()
        over_toggle = bool(self._toggle_rect is not None and self._toggle_rect.contains(pos))
        hit = self.column_at_local(pos)
        new_col_idx = hit[0] if hit is not None else -1
        changed = (over_toggle != self._hover_toggle) or (new_col_idx != self._hover_col_idx)
        self._hover_toggle = over_toggle
        self._hover_col_idx = new_col_idx
        if changed:
            if over_toggle:
                self.setCursor(Qt.PointingHandCursor)
                self.setToolTip(
                    "Click to collapse column list" if self._expanded
                    else f"Click to show all {len(self.columns)} columns"
                )
            elif new_col_idx >= 0:
                self.setCursor(Qt.CrossCursor)
                self.setToolTip(
                    f"Drag '{hit[1]}' onto a column in another table to create a relationship"
                )
            else:
                self.setCursor(Qt.OpenHandCursor if pos.y() <= self.HEADER_H else Qt.ArrowCursor)
                self.setToolTip(f"{self.name} ({self.role.upper()}) — drag header to move, right-click for options")
            self.update()
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        """Reset hover state when leaving the table card."""
        if self._hover_toggle or self._hover_col_idx >= 0:
            self._hover_toggle = False
            self._hover_col_idx = -1
            self.setCursor(Qt.ArrowCursor)
            self.setToolTip("")
            self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event) -> None:
        """Start column drag-to-link when pressing a column row, toggle expand, or drag card header."""
        if event.button() == Qt.LeftButton:
            pos = event.pos()
            if self._toggle_rect is not None and self._toggle_rect.contains(pos):
                self.set_expanded(not self._expanded)
                event.accept()
                return
            hit = self.column_at_local(pos)
            if hit is not None and self._canvas is not None:
                _, col_name = hit
                self._canvas._begin_column_drag(self, col_name, event.scenePos())
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        """Forward mouse moves during an active column drag-to-link."""
        if self._canvas is not None and self._canvas._is_column_dragging():
            self._canvas._update_column_drag(event.scenePos())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        """Finish column drag-to-link if active."""
        if self._canvas is not None and self._canvas._is_column_dragging():
            self._canvas._finish_column_drag(event.scenePos())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        """Show Power BI-style table card context menu."""
        if self._canvas is None:
            return
        menu = QMenu()
        other_role = "DIM" if self.role == "fact" else "FACT"
        act_role = menu.addAction(f"Switch Role to {other_role}")
        act_primary = menu.addAction("Set as Primary Table")
        act_primary.setEnabled(not self.is_default)
        act_link = menu.addAction("Create Link from This Table…")
        menu.addSeparator()
        act_delete = menu.addAction(f"Delete '{self.name}' from Model")
        chosen = menu.exec(event.screenPos())
        if chosen is act_role:
            self._canvas.table_role_toggled.emit(self.name)
        elif chosen is act_primary:
            self._canvas.table_default_requested.emit(self.name)
        elif chosen is act_link:
            self._canvas.table_link_requested.emit(self.name)
        elif chosen is act_delete:
            self._canvas.table_delete_requested.emit(self.name)
        event.accept()

    def boundingRect(self) -> QRectF:
        """Perform bounding rect."""
        return QRectF(0.0, 0.0, self.WIDTH, self._height)

    def anchor_left(self) -> QPointF:
        """Perform anchor left."""
        return self.scenePos() + QPointF(0.0, self._height * 0.5)

    def anchor_right(self) -> QPointF:
        """Perform anchor right."""
        return self.scenePos() + QPointF(self.WIDTH, self._height * 0.5)

    def center_scene(self) -> QPointF:
        """Perform center scene."""
        return self.scenePos() + QPointF(self.WIDTH * 0.5, self._height * 0.5)

    def scene_rect(self) -> QRectF:
        """Return this table card's bounding rectangle in scene coordinates."""
        pos = self.scenePos()
        return QRectF(pos.x(), pos.y(), self.WIDTH, self._height)

    def edge_anchor_scene(self, side: str, frac: float = 0.5) -> QPointF:
        """Return an anchor point on the top/bottom/left/right edge of this card."""
        pos = self.scenePos()
        f = max(0.15, min(0.85, float(frac)))
        if side == "top":
            return QPointF(pos.x() + self.WIDTH * f, pos.y())
        if side == "bottom":
            return QPointF(pos.x() + self.WIDTH * f, pos.y() + self._height)
        if side == "left":
            return QPointF(pos.x(), pos.y() + self._height * f)
        return QPointF(pos.x() + self.WIDTH, pos.y() + self._height * f)

    def itemChange(self, change, value):
        """Perform item change."""
        if change == QGraphicsItem.ItemPositionHasChanged:
            self.moved.emit()
        return super().itemChange(change, value)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        """Paint the table card with a theme-aware header, key indicators, and column rows."""
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.boundingRect()
        pal = _canvas_palette()

        # Header band (Indigo for FACT, Teal for DIM — adapts to Light/Dark theme)
        is_fact = self.role == "fact"
        hdr_color = QColor(pal["fact_hdr_bg"] if is_fact else pal["dim_hdr_bg"])
        hdr_fg = QColor(pal["fact_hdr_fg"] if is_fact else pal["dim_hdr_fg"])
        pill_bg = QColor(pal["fact_pill_bg"] if is_fact else pal["dim_pill_bg"])
        pill_bg.setAlpha(int(pal["fact_pill_alpha"] if is_fact else pal["dim_pill_alpha"]))

        hdr_path = QPainterPath()
        hdr_path.addRoundedRect(QRectF(0.0, 0.0, self.WIDTH, self.HEADER_H), 8.0, 8.0)
        hdr_path.addRect(QRectF(0.0, self.HEADER_H - 8.0, self.WIDTH, 8.0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(hdr_color))
        painter.drawPath(hdr_path.simplified())

        # Subtle divider below header band
        painter.setPen(QPen(QColor(pal["hdr_divider"]), 0.9))
        painter.drawLine(QPointF(0.5, self.HEADER_H), QPointF(self.WIDTH - 0.5, self.HEADER_H))

        # Card border
        border_col = QColor(pal["card_border_sel"] if (self.isSelected() or self.is_default) else pal["card_border"])
        painter.setPen(QPen(border_col, 1.8 if (self.isSelected() or self.is_default) else 1.1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(rect, 8.0, 8.0)

        # Table title + role pill
        title_font = QFont()
        title_font.setPointSize(9)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(hdr_fg)
        display = self.name if len(self.name) <= 17 else (self.name[:16] + "…")
        painter.drawText(
            QRectF(8.0, 0.0, self.WIDTH - 56.0, self.HEADER_H),
            Qt.AlignVCenter | Qt.AlignLeft,
            display,
        )

        pill_text = "FACT" if is_fact else "DIM"
        pill_rect = QRectF(self.WIDTH - 46.0, 6.0, 38.0, 18.0)
        painter.setBrush(QBrush(pill_bg))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(pill_rect, 4.0, 4.0)
        pill_font = QFont()
        pill_font.setPointSize(7)
        pill_font.setBold(True)
        painter.setFont(pill_font)
        painter.setPen(hdr_fg)
        painter.drawText(pill_rect, Qt.AlignCenter, pill_text)

        # Columns preview with hover/drop highlight and key indicators
        col_font = QFont()
        col_font.setPointSize(8)
        col_fg = QColor(pal["col_fg"])
        key_dot_col = QColor(pal["key_dot"])
        for idx, (col, crect) in enumerate(self._col_rects):
            if idx == self._drop_col_idx:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(QColor(13, 148, 136, 56)))
                painter.drawRoundedRect(crect, 4.0, 4.0)
            elif idx == self._hover_col_idx:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(QColor(79, 70, 229, 30)))
                painter.drawRoundedRect(crect, 4.0, 4.0)

            is_key = col in self.key_columns
            f = QFont(col_font)
            f.setBold(is_key)
            painter.setFont(f)
            if is_key:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(key_dot_col))
                painter.drawEllipse(QPointF(13.0, crect.center().y()), 3.0, 3.0)
                prefix_x = 20.0
            else:
                prefix_x = 11.0
            painter.setPen(col_fg)
            cdisp = col if len(col) <= 22 else (col[:21] + "…")
            painter.drawText(
                QRectF(prefix_x, crect.top(), self.WIDTH - prefix_x - 8.0, crect.height()),
                Qt.AlignVCenter | Qt.AlignLeft,
                cdisp if is_key else f"• {cdisp}",
            )

        if len(self.columns) > 5 and self._toggle_rect is not None:
            toggle_font = QFont(col_font)
            toggle_font.setUnderline(self._hover_toggle)
            painter.setFont(toggle_font)
            painter.setPen(QColor(pal["edge_active"] if self._hover_toggle else pal["more_fg"]))
            toggle_txt = (
                "− Show fewer cols" if self._expanded
                else f"+ {len(self.columns) - 5} more cols"
            )
            painter.drawText(
                QRectF(10.0, self._toggle_rect.top(), self.WIDTH - 20.0, self._toggle_rect.height()),
                Qt.AlignVCenter | Qt.AlignLeft,
                toggle_txt,
            )


class _NoodleEdge(QGraphicsPathItem):
    """Curved Power BI-style relationship line with ``1``/``*`` endpoints and midpoint pill."""

    def __init__(
        self,
        rel_id: str,
        src_node: _TableNode,
        dst_node: _TableNode,
        label: str,
        *,
        from_col: str = "",
        to_col: str = "",
        cardinality: str = "N:1",
        active: bool = True,
        fanout_risk: bool = False,
        on_select=None,
        canvas: Optional["RelationshipCanvas"] = None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__()
        self.rel_id = rel_id
        self.src_node = src_node
        self.dst_node = dst_node
        self.label = label
        self.from_col = from_col
        self.to_col = to_col
        self.cardinality = cardinality
        self.active = bool(active)
        self.fanout_risk = bool(fanout_risk)
        self._selected = False
        self._on_select = on_select
        self._canvas = canvas
        self._mid_point = QPointF(0.0, 0.0)
        self._p1 = QPointF(0.0, 0.0)
        self._p2 = QPointF(0.0, 0.0)
        self._p1_side = "right"
        self._p2_side = "left"

        self.setZValue(1.0)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.PointingHandCursor)
        self.update_geometry()

    def set_selected_state(self, selected: bool) -> None:
        """Set selected state."""
        self._selected = bool(selected)
        self.update()

    def update_geometry(
        self,
        *,
        src_port_frac: float = 0.5,
        dst_port_frac: float = 0.5,
        parallel_offset: float = 0.0,
    ) -> None:
        """Update geometry without crossing through card bodies (horizontal or vertical routing)."""
        r1 = self.src_node.scene_rect()
        r2 = self.dst_node.scene_rect()
        c1 = r1.center()
        c2 = r2.center()

        # Choose vertical routing when cards are stacked (or Star Schema DIM-above-FACT),
        # and horizontal routing when cards are cleanly separated left-to-right.
        vert_gap = max(r2.top() - r1.bottom(), r1.top() - r2.bottom())
        horiz_gap = max(r2.left() - r1.right(), r1.left() - r2.right())

        if vert_gap >= 24.0 and (horiz_gap < 40.0 or vert_gap >= horiz_gap * 0.45):
            if c1.y() >= c2.y():
                self._p1_side, self._p2_side = "top", "bottom"
                p1 = self.src_node.edge_anchor_scene("top", src_port_frac)
                p2 = self.dst_node.edge_anchor_scene("bottom", dst_port_frac)
                dy = max(42.0, abs(p2.y() - p1.y()) * 0.48)
                ctrl1 = QPointF(p1.x() + parallel_offset, p1.y() - dy)
                ctrl2 = QPointF(p2.x() + parallel_offset, p2.y() + dy)
            else:
                self._p1_side, self._p2_side = "bottom", "top"
                p1 = self.src_node.edge_anchor_scene("bottom", src_port_frac)
                p2 = self.dst_node.edge_anchor_scene("top", dst_port_frac)
                dy = max(42.0, abs(p2.y() - p1.y()) * 0.48)
                ctrl1 = QPointF(p1.x() + parallel_offset, p1.y() + dy)
                ctrl2 = QPointF(p2.x() + parallel_offset, p2.y() - dy)
        else:
            if c1.x() <= c2.x():
                self._p1_side, self._p2_side = "right", "left"
            else:
                self._p1_side, self._p2_side = "left", "right"
            p1 = self.src_node.col_anchor_scene(self.from_col, self._p1_side)
            p2 = self.dst_node.col_anchor_scene(self.to_col, self._p2_side)
            dx = max(48.0, abs(p2.x() - p1.x()) * 0.45)
            sign = 1.0 if p2.x() >= p1.x() else -1.0
            ctrl1 = QPointF(p1.x() + sign * dx, p1.y() + parallel_offset)
            ctrl2 = QPointF(p2.x() - sign * dx, p2.y() + parallel_offset)

        self._p1 = p1
        self._p2 = p2
        path = QPainterPath(p1)
        path.cubicTo(ctrl1, ctrl2, p2)
        self.setPath(path)
        self._mid_point = path.pointAtPercent(0.5)
        self.prepareGeometryChange()

    def _pill_rect(self) -> QRectF:
        """Perform pill rect."""
        font = QFont()
        font.setPointSize(8)
        font.setBold(self._selected)
        fm = QFontMetrics(font)
        text = self.label if len(self.label) <= 34 else (self.label[:33] + "…")
        tw = fm.horizontalAdvance(text) + 16.0
        th = 22.0
        return QRectF(
            self._mid_point.x() - tw * 0.5,
            self._mid_point.y() - th * 0.5,
            tw,
            th,
        )

    def shape(self) -> QPainterPath:
        """Perform shape."""
        stroker = QPainterPathStroker()
        stroker.setWidth(16.0)
        hit_path = stroker.createStroke(self.path())
        hit_path.addRoundedRect(self._pill_rect().adjusted(-4.0, -4.0, 4.0, 4.0), 10.0, 10.0)
        return hit_path

    def boundingRect(self) -> QRectF:
        """Perform bounding rect."""
        base = super().boundingRect()
        return base.adjusted(-100.0, -28.0, 100.0, 28.0)

    def mousePressEvent(self, event) -> None:
        """Handle mouse press interaction."""
        if callable(self._on_select):
            self._on_select(self.rel_id)
        event.accept()

    def contextMenuEvent(self, event) -> None:
        """Show Power BI-style relationship context menu."""
        if self._canvas is None:
            return
        if callable(self._on_select):
            self._on_select(self.rel_id)
        menu = QMenu()
        act_toggle = menu.addAction("Deactivate Relationship" if self.active else "Activate Relationship")
        menu.addSeparator()
        act_del = menu.addAction("Delete Relationship")
        chosen = menu.exec(event.screenPos())
        if chosen is act_toggle:
            self._canvas.relationship_toggle_active.emit(self.rel_id)
        elif chosen is act_del:
            self._canvas.relationship_delete_requested.emit(self.rel_id)
        event.accept()

    def paint(self, painter: QPainter, option, widget=None) -> None:
        """Paint the curved relationship edge, ``1``/``*`` badges, and midpoint pill."""
        painter.setRenderHint(QPainter.Antialiasing, True)
        pal = _canvas_palette()
        if not self.active:
            color = QColor(pal["edge_inactive"])
            style = Qt.DashLine
        elif self._selected:
            color = QColor(pal["edge_selected"])
            style = Qt.SolidLine
        elif self.fanout_risk:
            color = QColor(pal["edge_fanout"])
            style = Qt.SolidLine
        else:
            color = QColor(pal["edge_active"])
            style = Qt.SolidLine

        width = 3.2 if self._selected else 2.2
        pen = QPen(color, width, style, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(self.path())

        # Power BI endpoint cardinality badges ("1" / "*")
        m_from, m_to = _card_endpoints(self.cardinality)
        badge_font = QFont()
        badge_font.setPointSize(7)
        badge_font.setBold(True)
        painter.setFont(badge_font)
        for pt, side, marker in (
            (self._p1, self._p1_side, m_from),
            (self._p2, self._p2_side, m_to),
        ):
            if side == "top":
                center = QPointF(pt.x() + 12.0, pt.y() - 12.0)
            elif side == "bottom":
                center = QPointF(pt.x() + 12.0, pt.y() + 12.0)
            else:
                off_x = 12.0 if side == "right" else -12.0
                center = QPointF(pt.x() + off_x, pt.y() - 10.0)
            brect = QRectF(center.x() - 8.0, center.y() - 8.0, 16.0, 16.0)
            painter.setBrush(QBrush(QColor(pal["pill_bg"])))
            painter.setPen(QPen(color, 1.1))
            painter.drawEllipse(brect)
            painter.setPen(color)
            painter.drawText(brect, Qt.AlignCenter, marker)

        # Midpoint pill label
        font = QFont()
        font.setPointSize(8)
        font.setBold(self._selected)
        painter.setFont(font)
        fm = painter.fontMetrics()
        text = self.label if len(self.label) <= 34 else (self.label[:33] + "…")
        tw = fm.horizontalAdvance(text) + 14.0
        th = 20.0
        pill = QRectF(
            self._mid_point.x() - tw * 0.5,
            self._mid_point.y() - th * 0.5,
            tw,
            th,
        )
        painter.setBrush(QBrush(QColor(pal["pill_bg"])))
        painter.setPen(QPen(color, 1.3 if self._selected else 1.0))
        painter.drawRoundedRect(pill, 9.0, 9.0)
        painter.setPen(QColor(pal["pill_fg"]))
        painter.drawText(pill, Qt.AlignCenter, text)


class RelationshipCanvas(QGraphicsView):
    """Interactive Power BI-style Star Schema Model View canvas."""

    relationship_selected = Signal(str)
    link_requested = Signal(str, str, str, str)  # from_table, from_col, to_table, to_col
    table_role_toggled = Signal(str)
    table_default_requested = Signal(str)
    table_link_requested = Signal(str)
    table_delete_requested = Signal(str)
    relationship_toggle_active = Signal(str)
    relationship_delete_requested = Signal(str)

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumHeight(230)
        self._last_dark: Optional[bool] = None

        self._nodes: Dict[str, _TableNode] = {}
        self._edges: Dict[str, _NoodleEdge] = {}
        self._selected_rel_id: str = ""
        self._saved_positions: Dict[str, Tuple[float, float]] = {}

        # Drag-to-link transient state
        self._drag_src_node: Optional[_TableNode] = None
        self._drag_src_col: str = ""
        self._drag_line: Optional[QGraphicsPathItem] = None
        self._drag_hover_node: Optional[_TableNode] = None

        self.apply_theme()

    def apply_theme(self) -> None:
        """Apply Light or Dark theme styling to the canvas and repaint all items."""
        is_dark = _is_dark_theme()
        pal = _canvas_palette(is_dark)
        self._last_dark = is_dark
        self.setStyleSheet(
            f"QGraphicsView {{ border: 1px solid {pal['canvas_border']}; "
            f"border-radius: 6px; background: {pal['canvas_bg']}; }}"
        )
        self._scene.setBackgroundBrush(QBrush(QColor(pal["canvas_bg"])))
        self._scene.update()
        if self.viewport() is not None:
            self.viewport().update()

    def changeEvent(self, event) -> None:
        """Refresh canvas colours automatically when the application theme switches."""
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.PaletteChange,
            QEvent.StyleChange,
            QEvent.ApplicationPaletteChange,
        ):
            if self._last_dark != _is_dark_theme():
                self.apply_theme()

    def set_saved_positions(self, positions: Optional[Dict[str, Tuple[float, float]]]) -> None:
        """Restore saved table node positions before drawing the graph."""
        if positions:
            self._saved_positions.update(positions)

    @staticmethod
    def _compute_star_positions(
        dims: List[str],
        facts: List[str],
    ) -> Dict[str, Tuple[float, float]]:
        """Compute clean Power BI Star Schema positions: DIMs centered in top row, FACTs in bottom row."""
        pitch_x = 270.0
        card_w = _TableNode.WIDTH
        pos: Dict[str, Tuple[float, float]] = {}

        if dims and facts:
            row_w_dim = (len(dims) - 1) * pitch_x + card_w
            row_w_fact = (len(facts) - 1) * pitch_x + card_w
            total_w = max(row_w_dim, row_w_fact)
            dim_start_x = 36.0 + (total_w - row_w_dim) * 0.5
            fact_start_x = 36.0 + (total_w - row_w_fact) * 0.5
            for idx, name in enumerate(dims):
                pos[name] = (dim_start_x + idx * pitch_x, 24.0)
            for idx, name in enumerate(facts):
                pos[name] = (fact_start_x + idx * pitch_x, 265.0)
        else:
            all_names = facts or dims
            for idx, name in enumerate(all_names):
                pos[name] = (36.0 + idx * pitch_x, 48.0)
        return pos

    def auto_arrange(self) -> None:
        """Recompute clean Power BI Star Schema positions (DIMs top row, FACTs bottom row)."""
        self._saved_positions.clear()
        dims = [name for name, n in self._nodes.items() if n.role == "dim"]
        facts = [name for name, n in self._nodes.items() if n.role == "fact"]
        coords = self._compute_star_positions(dims, facts)
        for name, (px, py) in coords.items():
            if name in self._nodes:
                self._nodes[name].setPos(px, py)
        self._on_node_moved()
        self._scene.setSceneRect(self._scene.itemsBoundingRect().adjusted(-48, -48, 48, 48))

    # -- Column-to-column drag-and-drop linking -----------------------------

    def _is_column_dragging(self) -> bool:
        return self._drag_src_node is not None

    def _begin_column_drag(self, src_node: _TableNode, col_name: str, scene_pos: QPointF) -> None:
        self._drag_src_node = src_node
        self._drag_src_col = col_name
        pal = _canvas_palette()
        line = QGraphicsPathItem()
        pen = QPen(QColor(pal["edge_selected"]), 2.4, Qt.DashLine, Qt.RoundCap)
        line.setPen(pen)
        line.setZValue(10.0)
        self._scene.addItem(line)
        self._drag_line = line
        self._update_column_drag(scene_pos)

    def _update_column_drag(self, scene_pos: QPointF) -> None:
        if self._drag_src_node is None or self._drag_line is None:
            return
        side = "right" if scene_pos.x() >= self._drag_src_node.center_scene().x() else "left"
        p1 = self._drag_src_node.col_anchor_scene(self._drag_src_col, side)
        p2 = scene_pos
        dx = max(36.0, abs(p2.x() - p1.x()) * 0.4)
        sign = 1.0 if p2.x() >= p1.x() else -1.0
        path = QPainterPath(p1)
        path.cubicTo(QPointF(p1.x() + sign * dx, p1.y()), QPointF(p2.x() - sign * dx, p2.y()), p2)
        self._drag_line.setPath(path)

        # Highlight target column under cursor
        if self._drag_hover_node is not None:
            self._drag_hover_node.set_drop_highlight(-1)
            self._drag_hover_node = None
        for node in self._nodes.values():
            if node is self._drag_src_node:
                continue
            local = node.mapFromScene(scene_pos)
            hit = node.column_at_local(local)
            if hit is not None:
                node.set_drop_highlight(hit[0])
                self._drag_hover_node = node
                break

    def _finish_column_drag(self, scene_pos: QPointF) -> None:
        src_node = self._drag_src_node
        src_col = self._drag_src_col
        if self._drag_line is not None:
            self._scene.removeItem(self._drag_line)
            self._drag_line = None
        if self._drag_hover_node is not None:
            self._drag_hover_node.set_drop_highlight(-1)
            self._drag_hover_node = None
        self._drag_src_node = None
        self._drag_src_col = ""

        if src_node is None or not src_col:
            return
        for node in self._nodes.values():
            if node is src_node:
                continue
            local = node.mapFromScene(scene_pos)
            hit = node.column_at_local(local)
            if hit is not None:
                self.link_requested.emit(src_node.name, src_col, node.name, hit[1])
                return

    def mousePressEvent(self, event) -> None:
        """Deselect current noodle when clicking empty canvas background."""
        item = self.itemAt(event.pos())
        if item is None and event.button() == Qt.LeftButton:
            self._select_edge("")
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:
        """Delete the currently selected relationship edge on Delete or Backspace."""
        if event is not None and event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            if self._selected_rel_id and self._selected_rel_id in self._edges:
                self.relationship_delete_requested.emit(self._selected_rel_id)
                event.accept()
                return
        super().keyPressEvent(event)

    def set_graph(
        self,
        tables: List[dict],
        relationships: List[dict],
        *,
        default_table: str = "",
        selected_rel_id: str = "",
        diagnostics: Optional[Dict[str, dict]] = None,
    ) -> None:
        """Render *tables* and *relationships* onto the canvas."""
        if self._last_dark != _is_dark_theme():
            self.apply_theme()

        # Preserve any user-dragged node positions
        for name, node in self._nodes.items():
            pos = node.scenePos()
            self._saved_positions[name] = (pos.x(), pos.y())

        self._scene.clear()
        self._nodes.clear()
        self._edges.clear()
        self._drag_src_node = None
        self._drag_line = None
        self._drag_hover_node = None
        self._selected_rel_id = selected_rel_id
        diag_map = dict(diagnostics or {})

        if not tables:
            self._scene.setSceneRect(0, 0, 480, 180)
            return

        # Compute key columns per table so they get highlighted on table cards
        key_cols_by_table: Dict[str, Set[str]] = {}
        for r in relationships:
            ft, fc = str(r.get("from_table") or ""), str(r.get("from_col") or "")
            tt, tc = str(r.get("to_table") or ""), str(r.get("to_col") or "")
            if ft and fc:
                key_cols_by_table.setdefault(ft, set()).add(fc)
            if tt and tc:
                key_cols_by_table.setdefault(tt, set()).add(tc)

        # Compute clean Star Schema layout for any nodes without saved positions
        dims = [str(t["name"]) for t in tables if t.get("role", "fact") == "dim"]
        facts = [str(t["name"]) for t in tables if t.get("role", "fact") == "fact"]
        auto_pos = self._compute_star_positions(dims, facts)

        for t in tables:
            name = str(t["name"])
            node = _TableNode(
                name=name,
                role=str(t.get("role") or "fact"),
                columns=list(t.get("columns") or []),
                is_default=(name == default_table),
                key_columns=key_cols_by_table.get(name),
                canvas=self,
            )
            px, py = self._saved_positions.get(name, auto_pos.get(name, (28.0, 28.0)))
            node.setPos(px, py)
            node.moved.connect(self._on_node_moved)
            self._scene.addItem(node)
            self._nodes[name] = node

        for r in relationships:
            rid = str(r.get("id") or "")
            ft = str(r.get("from_table") or "")
            tt = str(r.get("to_table") or "")
            if ft not in self._nodes or tt not in self._nodes:
                continue
            fc = str(r.get("from_col") or "")
            tc = str(r.get("to_col") or "")
            card = str(r.get("cardinality") or "N:1")
            card_disp = {
                "N:1": "Many→One",
                "many_to_one": "Many→One",
                "1:1": "One:One",
                "one_to_one": "One:One",
                "1:N": "One→Many",
                "one_to_many": "One→Many",
                "M:N": "Many↔Many",
                "many_to_many": "Many↔Many",
            }.get(card, card)
            lbl = f"{fc} = {tc} ({card_disp})" if fc != tc else f"{fc} ({card_disp})"
            fanout = bool((diag_map.get(rid) or {}).get("fanout_risk", False))
            edge = _NoodleEdge(
                rid,
                self._nodes[ft],
                self._nodes[tt],
                lbl,
                from_col=fc,
                to_col=tc,
                cardinality=card,
                active=bool(r.get("active", True)),
                fanout_risk=fanout,
                on_select=self._select_edge,
                canvas=self,
            )
            edge.set_selected_state(rid == selected_rel_id)
            self._scene.addItem(edge)
            self._edges[rid] = edge

        self._refresh_all_edge_geometries()
        self._scene.setSceneRect(self._scene.itemsBoundingRect().adjusted(-48, -48, 48, 48))

    def _select_edge(self, rel_id: str) -> None:
        """Select edge (or deselect when *rel_id* is empty)."""
        self._selected_rel_id = rel_id
        for rid, edge in self._edges.items():
            edge.set_selected_state(bool(rel_id) and rid == rel_id)
        self.relationship_selected.emit(rel_id)

    def _refresh_all_edge_geometries(self) -> None:
        """Recompute all edge curves, fanning out shared hub ports and parallel/role-playing edges."""
        # Group edges by destination and source nodes to spread ports evenly
        by_dst: Dict[str, List[_NoodleEdge]] = {}
        by_src: Dict[str, List[_NoodleEdge]] = {}
        by_pair: Dict[Tuple[str, str], List[_NoodleEdge]] = {}
        for edge in self._edges.values():
            by_dst.setdefault(edge.dst_node.name, []).append(edge)
            by_src.setdefault(edge.src_node.name, []).append(edge)
            pair_k = (
                (edge.src_node.name, edge.dst_node.name)
                if edge.src_node.name <= edge.dst_node.name
                else (edge.dst_node.name, edge.src_node.name)
            )
            by_pair.setdefault(pair_k, []).append(edge)

        dst_fracs: Dict[str, float] = {}
        for _dst_name, elist in by_dst.items():
            if len(elist) == 1:
                dst_fracs[elist[0].rel_id] = 0.5
            else:
                elist_sorted = sorted(
                    elist,
                    key=lambda e: (e.src_node.center_scene().x(), e.from_col, e.to_col, e.rel_id),
                )
                n = len(elist_sorted)
                for idx, e in enumerate(elist_sorted):
                    dst_fracs[e.rel_id] = 0.22 + (0.56 * idx / (n - 1))

        src_fracs: Dict[str, float] = {}
        for _src_name, elist in by_src.items():
            if len(elist) == 1:
                src_fracs[elist[0].rel_id] = 0.5
            else:
                elist_sorted = sorted(
                    elist,
                    key=lambda e: (e.dst_node.center_scene().x(), e.from_col, e.to_col, e.rel_id),
                )
                n = len(elist_sorted)
                for idx, e in enumerate(elist_sorted):
                    src_fracs[e.rel_id] = 0.22 + (0.56 * idx / (n - 1))

        # Offset parallel/role-playing edges (e.g. OrderDate & ShipDate to Calendar)
        parallel_offsets: Dict[str, float] = {}
        for _pair_k, plist in by_pair.items():
            if len(plist) <= 1:
                parallel_offsets[plist[0].rel_id] = 0.0
            else:
                plist_sorted = sorted(
                    plist,
                    key=lambda e: (0 if e.active else 1, e.from_col, e.to_col, e.rel_id),
                )
                k = len(plist_sorted)
                for idx, e in enumerate(plist_sorted):
                    parallel_offsets[e.rel_id] = (idx - (k - 1) * 0.5) * 38.0

        for edge in self._edges.values():
            edge.update_geometry(
                src_port_frac=src_fracs.get(edge.rel_id, 0.5),
                dst_port_frac=dst_fracs.get(edge.rel_id, 0.5),
                parallel_offset=parallel_offsets.get(edge.rel_id, 0.0),
            )

    def _on_node_moved(self) -> None:
        """Handle the node moved event."""
        self._refresh_all_edge_geometries()

    def node_positions(self) -> Dict[str, Tuple[float, float]]:
        """Perform node positions."""
        return {
            name: (round(node.scenePos().x(), 1), round(node.scenePos().y(), 1))
            for name, node in self._nodes.items()
        }
