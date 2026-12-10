"""desktop/widgets/relationship_canvas.py -- Interactive Tableau-style Relationship Canvas.

Renders logical tables as draggable rounded cards connected by curved cubic
Bezier "noodle" edges displaying join keys and cardinality (``N:1``, ``1:1``,
``1:N``, ``M:N``). Clicking a noodle selects that relationship for editing.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPainterPathStroker, QPen
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
)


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
        super().__init__()
        self.name = name
        self.role = role if role in ("fact", "dim") else "fact"
        self.columns = list(columns or [])
        self.is_default = bool(is_default)
        self._preview_cols = self.columns[:4]
        extra = 1 if len(self.columns) > 4 else 0
        self._height = self.HEADER_H + 14.0 + (len(self._preview_cols) + extra) * self.ROW_H
        self._height = max(self._height, 76.0)

        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setZValue(2.0)

    def boundingRect(self) -> QRectF:
        return QRectF(0.0, 0.0, self.WIDTH, self._height)

    def anchor_left(self) -> QPointF:
        return self.scenePos() + QPointF(0.0, self._height * 0.5)

    def anchor_right(self) -> QPointF:
        return self.scenePos() + QPointF(self.WIDTH, self._height * 0.5)

    def center_scene(self) -> QPointF:
        return self.scenePos() + QPointF(self.WIDTH * 0.5, self._height * 0.5)

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionHasChanged:
            self.moved.emit()
        return super().itemChange(change, value)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.boundingRect()

        # Card body
        body_bg = QColor("#1e2433")
        border_col = QColor("#818cf8") if self.isSelected() else QColor("#384259")
        painter.setPen(QPen(border_col, 1.6 if self.isSelected() else 1.1))
        painter.setBrush(QBrush(body_bg))
        painter.drawRoundedRect(rect, 8.0, 8.0)

        # Header band (Indigo for FACT, Teal for DIM)
        hdr_color = QColor("#4f46e5") if self.role == "fact" else QColor("#0d9488")
        hdr_path = QPainterPath()
        hdr_path.addRoundedRect(QRectF(0.0, 0.0, self.WIDTH, self.HEADER_H), 8.0, 8.0)
        # Square off bottom corners of header band
        hdr_path.addRect(QRectF(0.0, self.HEADER_H - 8.0, self.WIDTH, 8.0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(hdr_color))
        painter.drawPath(hdr_path.simplified())

        # Table title + role pill
        title_font = QFont()
        title_font.setPointSize(9)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor("#ffffff"))
        display = self.name if len(self.name) <= 16 else (self.name[:15] + "…")
        painter.drawText(
            QRectF(8.0, 0.0, self.WIDTH - 56.0, self.HEADER_H),
            Qt.AlignVCenter | Qt.AlignLeft,
            display,
        )

        pill_text = "FACT" if self.role == "fact" else "DIM"
        pill_rect = QRectF(self.WIDTH - 46.0, 6.0, 38.0, 18.0)
        painter.setBrush(QBrush(QColor(255, 255, 255, 42)))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(pill_rect, 4.0, 4.0)
        pill_font = QFont()
        pill_font.setPointSize(7)
        pill_font.setBold(True)
        painter.setFont(pill_font)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(pill_rect, Qt.AlignCenter, pill_text)

        # Columns preview
        col_font = QFont()
        col_font.setPointSize(8)
        painter.setFont(col_font)
        y = self.HEADER_H + 6.0
        for col in self._preview_cols:
            painter.setPen(QColor("#cbd5e1"))
            cdisp = col if len(col) <= 22 else (col[:21] + "…")
            painter.drawText(
                QRectF(10.0, y, self.WIDTH - 20.0, self.ROW_H),
                Qt.AlignVCenter | Qt.AlignLeft,
                f"• {cdisp}",
            )
            y += self.ROW_H

        if len(self.columns) > 4:
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(
                QRectF(10.0, y, self.WIDTH - 20.0, self.ROW_H),
                Qt.AlignVCenter | Qt.AlignLeft,
                f"+ {len(self.columns) - 4} more cols",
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
        self._selected = bool(selected)
        self.update()

    def update_geometry(self) -> None:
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
        stroker = QPainterPathStroker()
        stroker.setWidth(16.0)
        hit_path = stroker.createStroke(self.path())
        hit_path.addRoundedRect(self._pill_rect().adjusted(-4.0, -4.0, 4.0, 4.0), 10.0, 10.0)
        return hit_path

    def boundingRect(self) -> QRectF:
        base = super().boundingRect()
        return base.adjusted(-90.0, -24.0, 90.0, 24.0)

    def mousePressEvent(self, event) -> None:
        if callable(self._on_select):
            self._on_select(self.rel_id)
        event.accept()

    def paint(self, painter: QPainter, option, widget=None) -> None:
        painter.setRenderHint(QPainter.Antialiasing, True)
        if not self.active:
            color = QColor("#64748b")
            style = Qt.DashLine
        elif self._selected:
            color = QColor("#f59e0b")
            style = Qt.SolidLine
        elif self.fanout_risk:
            color = QColor("#ef4444")
            style = Qt.SolidLine
        else:
            color = QColor("#818cf8")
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
        painter.setBrush(QBrush(QColor("#0f172a")))
        painter.setPen(QPen(color, 1.3 if self._selected else 1.0))
        painter.drawRoundedRect(pill, 9.0, 9.0)
        painter.setPen(QColor("#f8fafc"))
        painter.drawText(pill, Qt.AlignCenter, text)


class RelationshipCanvas(QGraphicsView):
    """Interactive visual canvas for Star Schema / Tableau-style relationships."""

    relationship_selected = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        self.setMinimumHeight(210)
        self.setStyleSheet(
            "QGraphicsView { border: 1px solid rgba(128,128,128,0.28); "
            "border-radius: 6px; background: #131824; }"
        )

        self._nodes: Dict[str, _TableNode] = {}
        self._edges: Dict[str, _NoodleEdge] = {}
        self._selected_rel_id: str = ""
        self._saved_positions: Dict[str, Tuple[float, float]] = {}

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
        for edge in self._edges.values():
            edge.update_geometry()

    def _select_edge(self, rel_id: str) -> None:
        self._selected_rel_id = rel_id
        for rid, edge in self._edges.items():
            edge.set_selected_state(rid == rel_id)
        self.relationship_selected.emit(rel_id)

    def node_positions(self) -> Dict[str, Tuple[float, float]]:
        out: Dict[str, Tuple[float, float]] = {}
        for name, node in self._nodes.items():
            pos = node.scenePos()
            out[name] = (float(pos.x()), float(pos.y()))
        return out
