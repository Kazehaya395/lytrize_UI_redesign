"""desktop/widgets/relationship_canvas.py -- Interactive Tableau-style Relationship Canvas.

Renders logical tables as draggable rounded cards connected by curved cubic
Bezier "noodle" edges displaying join keys and cardinality (``N:1``, ``1:1``,
``1:N``, ``M:N``). Clicking a noodle selects that relationship for editing.
Adapts dynamically to Light and Dark themes with transparent card bodies that
inherit the canvas background color.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPainterPathStroker, QPen
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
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
        "more_fg": "#64748b",
        "edge_active": "#4f46e5",
        "edge_selected": "#d97706",
        "edge_fanout": "#dc2626",
        "edge_inactive": "#94a3b8",
        "pill_bg": "#ffffff",
        "pill_fg": "#0f172a",
    }


class _TableNode(QGraphicsObject):
    """Draggable card representing one logical table in the Star Schema."""

    moved = Signal()

    WIDTH = 186.0
    HEADER_H = 30.0
    ROW_H = 18.0

    def __init__(
        self,
        name: str,
        role: str,
        columns: List[str],
        *,
        is_default: bool = False,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__()
        self.name = name
        self.role = role if role in ("fact", "dim") else "fact"
        self.columns = list(columns or [])
        self.is_default = bool(is_default)
        self._expanded: bool = False
        self._hover_toggle: bool = False
        self._toggle_rect: Optional[QRectF] = None
        self._preview_cols: List[str] = []
        self._height: float = 76.0
        self._recompute_layout()

        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self.setZValue(2.0)

    def _recompute_layout(self) -> None:
        """Compute visible column slice, card height, and clickable expand/collapse rect."""
        self._preview_cols = list(self.columns) if self._expanded else list(self.columns[:4])
        has_toggle = len(self.columns) > 4
        extra = 1 if has_toggle else 0
        self._height = max(76.0, self.HEADER_H + 14.0 + (len(self._preview_cols) + extra) * self.ROW_H)
        if has_toggle:
            toggle_y = self.HEADER_H + 6.0 + len(self._preview_cols) * self.ROW_H
            self._toggle_rect = QRectF(8.0, toggle_y, self.WIDTH - 16.0, self.ROW_H)
        else:
            self._toggle_rect = None

    def set_expanded(self, expanded: bool) -> None:
        """Expand or collapse the card's column list and re-anchor connected edges."""
        new_state = bool(expanded) and (len(self.columns) > 4)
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

    def hoverMoveEvent(self, event) -> None:
        """Show pointing-hand cursor and tooltip when hovering the +N more toggle."""
        over = bool(self._toggle_rect is not None and self._toggle_rect.contains(event.pos()))
        if over != self._hover_toggle:
            self._hover_toggle = over
            self.setCursor(Qt.PointingHandCursor if over else Qt.ArrowCursor)
            if over:
                self.setToolTip(
                    "Click to collapse column list" if self._expanded
                    else f"Click to show all {len(self.columns)} columns"
                )
            else:
                self.setToolTip("")
            self.update()
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        """Reset hover state when leaving the table card."""
        if self._hover_toggle:
            self._hover_toggle = False
            self.setCursor(Qt.ArrowCursor)
            self.setToolTip("")
            self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event) -> None:
        """Toggle expanded column list when clicking '+N more cols' or '− Show fewer cols'."""
        if (
            event.button() == Qt.LeftButton
            and self._toggle_rect is not None
            and self._toggle_rect.contains(event.pos())
        ):
            self.set_expanded(not self._expanded)
            event.accept()
            return
        super().mousePressEvent(event)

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

    def itemChange(self, change, value):
        """Perform item change."""
        if change == QGraphicsItem.ItemPositionHasChanged:
            self.moved.emit()
        return super().itemChange(change, value)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        """Paint the table card with a theme-aware header and transparent body."""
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

        # Transparent card body border (inherits canvas background dynamically)
        border_col = QColor(pal["card_border_sel"] if self.isSelected() else pal["card_border"])
        painter.setPen(QPen(border_col, 1.6 if self.isSelected() else 1.1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(rect, 8.0, 8.0)

        # Table title + role pill
        title_font = QFont()
        title_font.setPointSize(9)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(hdr_fg)
        display = self.name if len(self.name) <= 16 else (self.name[:15] + "…")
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

        # Columns preview
        col_font = QFont()
        col_font.setPointSize(8)
        painter.setFont(col_font)
        y = self.HEADER_H + 6.0
        col_fg = QColor(pal["col_fg"])
        for col in self._preview_cols:
            painter.setPen(col_fg)
            cdisp = col if len(col) <= 22 else (col[:21] + "…")
            painter.drawText(
                QRectF(10.0, y, self.WIDTH - 20.0, self.ROW_H),
                Qt.AlignVCenter | Qt.AlignLeft,
                f"• {cdisp}",
            )
            y += self.ROW_H

        if len(self.columns) > 4:
            toggle_font = QFont(col_font)
            toggle_font.setUnderline(self._hover_toggle)
            painter.setFont(toggle_font)
            painter.setPen(QColor(pal["edge_active"] if self._hover_toggle else pal["more_fg"]))
            toggle_txt = (
                "− Show fewer cols" if self._expanded
                else f"+ {len(self.columns) - 4} more cols"
            )
            painter.drawText(
                QRectF(10.0, y, self.WIDTH - 20.0, self.ROW_H),
                Qt.AlignVCenter | Qt.AlignLeft,
                toggle_txt,
            )


class _NoodleEdge(QGraphicsPathItem):
    """Curved Tableau-style connector between two table cards."""

    def __init__(
        self,
        rel_id: str,
        src_node: _TableNode,
        dst_node: _TableNode,
        label: str,
        *,
        active: bool = True,
        fanout_risk: bool = False,
        on_select=None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__()
        self.rel_id = rel_id
        self.src_node = src_node
        self.dst_node = dst_node
        self.label = label
        self.active = bool(active)
        self.fanout_risk = bool(fanout_risk)
        self._selected = False
        self._on_select = on_select
        self._mid_point = QPointF(0.0, 0.0)

        self.setZValue(1.0)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.PointingHandCursor)
        self.update_geometry()

    def set_selected_state(self, selected: bool) -> None:
        """Set selected state."""
        self._selected = bool(selected)
        self.update()

    def update_geometry(self) -> None:
        """Update geometry."""
        c1 = self.src_node.center_scene()
        c2 = self.dst_node.center_scene()
        if c1.x() <= c2.x():
            p1 = self.src_node.anchor_right()
            p2 = self.dst_node.anchor_left()
        else:
            p1 = self.src_node.anchor_left()
            p2 = self.dst_node.anchor_right()

        dx = max(48.0, abs(p2.x() - p1.x()) * 0.45)
        sign = 1.0 if p2.x() >= p1.x() else -1.0
        ctrl1 = QPointF(p1.x() + sign * dx, p1.y())
        ctrl2 = QPointF(p2.x() - sign * dx, p2.y())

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
        text = self.label if len(self.label) <= 32 else (self.label[:31] + "…")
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
        return base.adjusted(-90.0, -24.0, 90.0, 24.0)

    def mousePressEvent(self, event) -> None:
        """Handle mouse press interaction."""
        if callable(self._on_select):
            self._on_select(self.rel_id)
        event.accept()

    def paint(self, painter: QPainter, option, widget=None) -> None:
        """Paint the curved relationship edge and theme-aware midpoint pill."""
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

        # Midpoint pill label
        font = QFont()
        font.setPointSize(8)
        font.setBold(self._selected)
        painter.setFont(font)
        fm = painter.fontMetrics()
        text = self.label if len(self.label) <= 32 else (self.label[:31] + "…")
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
    """Interactive visual canvas for Star Schema / Tableau-style relationships."""

    relationship_selected = Signal(str)

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        self.setMinimumHeight(210)
        self._last_dark: Optional[bool] = None

        self._nodes: Dict[str, _TableNode] = {}
        self._edges: Dict[str, _NoodleEdge] = {}
        self._selected_rel_id: str = ""
        self._saved_positions: Dict[str, Tuple[float, float]] = {}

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
        self._selected_rel_id = selected_rel_id
        diag_map = dict(diagnostics or {})

        if not tables:
            self._scene.setSceneRect(0, 0, 480, 180)
            return

        # Compute clean Star Schema layout for any nodes without saved positions
        facts = [t for t in tables if t.get("role", "fact") == "fact"]
        dims = [t for t in tables if t.get("role", "fact") == "dim"]
        if not facts:
            facts = tables[:1]
            dims = tables[1:]

        auto_pos: Dict[str, Tuple[float, float]] = {}
        for idx, t in enumerate(facts):
            auto_pos[t["name"]] = (24.0, 24.0 + idx * 145.0)
        for idx, t in enumerate(dims):
            auto_pos[t["name"]] = (340.0, 24.0 + idx * 135.0)

        for t in tables:
            name = str(t["name"])
            node = _TableNode(
                name=name,
                role=str(t.get("role") or "fact"),
                columns=list(t.get("columns") or []),
                is_default=(name == default_table),
            )
            px, py = self._saved_positions.get(name, auto_pos.get(name, (24.0, 24.0)))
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
                "1:1": "One:One",
                "1:N": "One→Many",
                "M:N": "Many↔Many",
            }.get(card, card)
            lbl = f"{fc} = {tc} ({card_disp})" if fc != tc else f"{fc} ({card_disp})"
            fanout = bool((diag_map.get(rid) or {}).get("fanout_risk", False))
            edge = _NoodleEdge(
                rid,
                self._nodes[ft],
                self._nodes[tt],
                lbl,
                active=bool(r.get("active", True)),
                fanout_risk=fanout,
                on_select=self._select_edge,
            )
            edge.set_selected_state(rid == selected_rel_id)
            self._scene.addItem(edge)
            self._edges[rid] = edge

        bounds = self._scene.itemsBoundingRect().adjusted(-30.0, -24.0, 30.0, 24.0)
        self._scene.setSceneRect(bounds)

    def _on_node_moved(self) -> None:
        """Handle the node moved event."""
        for edge in self._edges.values():
            edge.update_geometry()

    def _select_edge(self, rel_id: str) -> None:
        """Select edge."""
        self._selected_rel_id = rel_id
        for rid, edge in self._edges.items():
            edge.set_selected_state(rid == rel_id)
        self.relationship_selected.emit(rel_id)

    def node_positions(self) -> Dict[str, Tuple[float, float]]:
        """Perform node positions."""
        out: Dict[str, Tuple[float, float]] = {}
        for name, node in self._nodes.items():
            pos = node.scenePos()
            out[name] = (float(pos.x()), float(pos.y()))
        return out
