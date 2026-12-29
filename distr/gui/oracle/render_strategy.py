"""RenderStrategy — polymorphic rendering based on skin type.

Provides an abstract base class and three concrete implementations:
- OracleRenderer: round shape, ellipse mask, border, shadow, glow-on-hold
- AvatarRenderer: square shape, transparent background, no border/shadow
- VisualizerRenderer: configurable geometric/freeform shape, transparent or
  fixed backdrop, always clickable/draggable for procedural visualizer skins

A factory function ``create_renderer`` selects the correct strategy from a
SkinConfig object.

Requirements: 3.1, 3.2, 3.3, 3.4, 3.6, 4.1, 4.2
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QPainter,
    QPainterPath,
    QPolygonF,
    QRegion,
)
from PySide6.QtWidgets import QMainWindow

from distr.core.skin_config import SkinConfig, VisualizationConfig


def build_shape_path(
    shape: str,
    width: int,
    height: int,
    corner_radius: float = 0.18,
) -> QPainterPath:
    """Build a QPainterPath for a visualizer or window clip shape."""
    w = max(1.0, float(width))
    h = max(1.0, float(height))
    path = QPainterPath()
    kind = (shape or "freeform").strip().lower()

    if kind in ("circle", "round"):
        side = min(w, h)
        ox = (w - side) * 0.5
        oy = (h - side) * 0.5
        path.addEllipse(QRectF(ox, oy, side, side))
    elif kind == "oval":
        path.addEllipse(QRectF(0.0, 0.0, w, h))
    elif kind == "rounded_square":
        r = max(0.0, min(0.5, float(corner_radius))) * min(w, h)
        path.addRoundedRect(QRectF(0.0, 0.0, w, h), r, r)
    elif kind == "triangle":
        poly = QPolygonF([
            QPointF(w * 0.5, 0.0),
            QPointF(w, h),
            QPointF(0.0, h),
        ])
        path.addPolygon(poly)
        path.closeSubpath()
    elif kind == "diamond":
        poly = QPolygonF([
            QPointF(w * 0.5, 0.0),
            QPointF(w, h * 0.5),
            QPointF(w * 0.5, h),
            QPointF(0.0, h * 0.5),
        ])
        path.addPolygon(poly)
        path.closeSubpath()
    elif kind == "hexagon":
        cx, cy = w * 0.5, h * 0.5
        rx, ry = w * 0.5, h * 0.5
        pts = []
        for idx in range(6):
            angle = math.radians(60 * idx - 90)
            pts.append(QPointF(cx + rx * math.cos(angle), cy + ry * math.sin(angle)))
        path.addPolygon(QPolygonF(pts))
        path.closeSubpath()
    elif kind == "cloud":
        path.addEllipse(QRectF(w * 0.14, h * 0.34, w * 0.38, h * 0.42))
        path.addEllipse(QRectF(w * 0.32, h * 0.16, w * 0.42, h * 0.48))
        path.addEllipse(QRectF(w * 0.50, h * 0.32, w * 0.38, h * 0.44))
        path.addRoundedRect(QRectF(w * 0.14, h * 0.46, w * 0.72, h * 0.34), h * 0.16, h * 0.16)
    elif kind == "teardrop":
        path.moveTo(w * 0.5, h * 0.04)
        path.cubicTo(w * 0.96, h * 0.46, w * 0.94, h * 0.96, w * 0.5, h * 0.96)
        path.cubicTo(w * 0.06, h * 0.96, w * 0.04, h * 0.46, w * 0.5, h * 0.04)
        path.closeSubpath()
    else:
        # "square" or "freeform"
        path.addRect(QRectF(0.0, 0.0, w, h))

    return path


class RenderStrategy(ABC):
    """Abstract base for skin-type-specific rendering."""

    @abstractmethod
    def setup_window(self, window: QMainWindow) -> None:
        """Apply window flags, masks, and attributes for this skin type."""

    @abstractmethod
    def paint(self, painter: QPainter, content_rect: QRect) -> None:
        """Paint the background / border / shadow inside *content_rect*."""

    @abstractmethod
    def create_mask(self, width: int, height: int) -> QRegion:
        """Return a QRegion mask for the given dimensions."""


class OracleRenderer(RenderStrategy):
    """Round shape, border, shadow, glow-on-hold (Req 3.1-3.4, 3.6)."""

    def __init__(self, *, border: bool = True, shadow: bool = True, glow_on_hold: bool = True) -> None:
        self.border = border
        self.shadow = shadow
        self.glow_on_hold = glow_on_hold

    def setup_window(self, window: QMainWindow) -> None:
        window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        mask = self.create_mask(window.width(), window.height())
        window.setMask(mask)

    def paint(self, painter: QPainter, content_rect: QRect) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self.shadow:
            halo_rect = content_rect.adjusted(-2, -2, 2, 2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(0, 0, 0, 80)))
            painter.drawEllipse(halo_rect)

        painter.setBrush(QBrush(QColor(0, 0, 0)))
        if self.border:
            painter.setPen(QColor(0, 0, 0, 220))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(content_rect)

    def create_mask(self, width: int, height: int) -> QRegion:
        return QRegion(0, 0, width, height, QRegion.RegionType.Ellipse)


class AvatarRenderer(RenderStrategy):
    """Square shape, transparent background, no border/shadow (Req 4.1, 4.2)."""

    def setup_window(self, window: QMainWindow) -> None:
        window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # No mask — full rectangular window, transparency handled by WA_TranslucentBackground

    def paint(self, painter: QPainter, content_rect: QRect) -> None:
        # Transparent background — nothing to paint
        pass

    def create_mask(self, width: int, height: int) -> QRegion:
        return QRegion(0, 0, width, height, QRegion.RegionType.Rectangle)


class VisualizerRenderer(RenderStrategy):
    """Configurable shape + transparent/fixed background for procedural visualizer skins."""

    def __init__(self, visualization: VisualizationConfig | None = None) -> None:
        self.visualization = visualization or VisualizationConfig()

    def setup_window(self, window: QMainWindow) -> None:
        window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # Clear any 1-bit QRegion mask so antialiased QPainterPath + WA_TranslucentBackground
        # render completely soft edges without a jagged macOS contour.
        window.clearMask()

    def paint(self, painter: QPainter, content_rect: QRect) -> None:
        # Transparent background: VisualizerWidget paints the soft mist and optional border.
        pass

    def create_mask(self, width: int, height: int) -> QRegion:
        shape = (self.visualization.shape or "freeform").strip().lower()
        if shape in ("freeform", "square"):
            return QRegion(0, 0, width, height, QRegion.RegionType.Rectangle)
        if shape == "oval":
            return QRegion(0, 0, width, height, QRegion.RegionType.Ellipse)
        path = build_shape_path(shape, width, height, self.visualization.corner_radius)
        return QRegion(path.toFillPolygon().toPolygon())


def create_renderer(config: SkinConfig) -> RenderStrategy:
    """Factory: return the correct RenderStrategy for *config*.

    - ``"oracle"`` type -> OracleRenderer
    - ``"visualizer"`` type -> VisualizerRenderer
    - ``"avatar"`` type -> AvatarRenderer
    """
    if config.type == "oracle":
        return OracleRenderer(
            border=config.rendering.border,
            shadow=config.rendering.shadow,
            glow_on_hold=config.rendering.glow_on_hold,
        )
    if config.type == "visualizer":
        return VisualizerRenderer(config.visualization)
    return AvatarRenderer()
