"""Click-through transparent PyQt6 screen annotation overlay.

Subscribes to ``ScreenAnnotationBus`` and draws floating labels, bounding boxes,
arrows, and live checklists directly on top of any macOS/desktop application
without intercepting mouse clicks or keyboard focus.
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger("distr.gui.screen_overlay")

_OVERLAY_SINGLETON = None
_MAIN_THREAD_DISPATCHER = None
_DISPATCHER_LOCK = threading.Lock()

try:
    from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
    from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPen, QPolygonF
    from PyQt6.QtWidgets import QApplication, QWidget
    _HAS_QT = True
except Exception:
    _HAS_QT = False


if _HAS_QT:
    class ScreenAnnotationOverlay(QWidget):
        """Full-screen transparent click-through annotation layer."""

        _annotations_updated = pyqtSignal(list)

        def __init__(self, parent=None):
            super().__init__(parent)
            self._items: List[Dict[str, Any]] = []
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setWindowFlags(flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self._annotations_updated.connect(self._apply_snapshot)
            self._sync_geometry()

        def _sync_geometry(self) -> None:
            screen = QApplication.primaryScreen()
            if screen is not None:
                self.setGeometry(screen.geometry())

        def push_snapshot(self, items: List[Dict[str, Any]]) -> None:
            """Thread-safe entry point called by ScreenAnnotationBus."""
            self._annotations_updated.emit(list(items or []))

        def _apply_snapshot(self, items: List[Dict[str, Any]]) -> None:
            self._items = items
            if not items:
                if self.isVisible():
                    self.hide()
                return
            self._sync_geometry()
            if not self.isVisible():
                self.show()
            self.update()

        def paintEvent(self, _event) -> None:
            if not self._items:
                return
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            w = float(max(1, self.width()))
            h = float(max(1, self.height()))

            for item in self._items:
                kind = item.get("kind", "label")
                color = QColor(str(item.get("color") or "#22d3ee"))
                x = float(item.get("norm_x", 0.5)) * w
                y = float(item.get("norm_y", 0.5)) * h
                font_size = int(item.get("font_size") or 16)
                font = QFont("SF Pro Display", font_size, QFont.Weight.DemiBold)
                painter.setFont(font)

                if kind == "label":
                    self._draw_label(painter, x, y, str(item.get("text") or ""), color)
                elif kind == "box":
                    bw = float(item.get("norm_w", 0.15)) * w
                    bh = float(item.get("norm_h", 0.08)) * h
                    self._draw_box(painter, x, y, bw, bh, str(item.get("text") or ""), color)
                elif kind == "arrow":
                    tx = float(item.get("to_x") if item.get("to_x") is not None else 0.6) * w
                    ty = float(item.get("to_y") if item.get("to_y") is not None else 0.6) * h
                    self._draw_arrow(painter, x, y, tx, ty, str(item.get("text") or ""), color)
                elif kind == "checklist":
                    self._draw_checklist(
                        painter, x, y, str(item.get("text") or ""), item.get("items") or [], color
                    )
            painter.end()

        @staticmethod
        def _draw_label(painter: QPainter, x: float, y: float, text: str, color: QColor) -> None:
            if not text:
                return
            fm = painter.fontMetrics()
            rect = fm.boundingRect(text)
            pad_x, pad_y = 12, 7
            box = QRectF(x, y, rect.width() + pad_x * 2, rect.height() + pad_y * 2)
            bg = QColor(15, 23, 42, 215)
            painter.setBrush(QBrush(bg))
            painter.setPen(QPen(color, 2.0))
            painter.drawRoundedRect(box, 8.0, 8.0)
            painter.setPen(QPen(color))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)

        @staticmethod
        def _draw_box(
            painter: QPainter, x: float, y: float, bw: float, bh: float, label: str, color: QColor
        ) -> None:
            fill = QColor(color)
            fill.setAlpha(35)
            painter.setBrush(QBrush(fill))
            painter.setPen(QPen(color, 2.5))
            painter.drawRoundedRect(QRectF(x, y, max(16.0, bw), max(16.0, bh)), 6.0, 6.0)
            if label:
                ScreenAnnotationOverlay._draw_label(painter, x, max(4.0, y - 34.0), label, color)

        @staticmethod
        def _draw_arrow(
            painter: QPainter, x1: float, y1: float, x2: float, y2: float, label: str, color: QColor
        ) -> None:
            painter.setPen(QPen(color, 3.0))
            painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))
            angle = math.atan2(y2 - y1, x2 - x1)
            head_len = 14.0
            p1 = QPointF(x2 - head_len * math.cos(angle - 0.45), y2 - head_len * math.sin(angle - 0.45))
            p2 = QPointF(x2 - head_len * math.cos(angle + 0.45), y2 - head_len * math.sin(angle + 0.45))
            painter.setBrush(QBrush(color))
            painter.drawPolygon(QPolygonF([QPointF(x2, y2), p1, p2]))
            if label:
                ScreenAnnotationOverlay._draw_label(painter, (x1 + x2) / 2.0, (y1 + y2) / 2.0 - 24.0, label, color)

        @staticmethod
        def _draw_checklist(
            painter: QPainter, x: float, y: float, title: str, items: List[Dict[str, Any]], color: QColor
        ) -> None:
            lines = ([title] if title else []) + [
                f"{'[x]' if it.get('done') else '[ ]'} {it.get('text', '')}"
                for it in items[:10]
            ]
            if not lines:
                return
            fm = painter.fontMetrics()
            max_w = max(fm.horizontalAdvance(line) for line in lines)
            line_h = fm.height() + 6
            box = QRectF(x, y, max_w + 28, line_h * len(lines) + 18)
            painter.setBrush(QBrush(QColor(15, 23, 42, 225)))
            painter.setPen(QPen(color, 2.0))
            painter.drawRoundedRect(box, 10.0, 10.0)
            painter.setPen(QPen(QColor("#f8fafc")))
            cur_y = y + 10 + fm.ascent()
            for idx, line in enumerate(lines):
                if idx == 0 and title:
                    painter.setPen(QPen(color))
                else:
                    painter.setPen(QPen(QColor("#f8fafc")))
                painter.drawText(QPointF(x + 14, cur_y), line)
                cur_y += line_h


if _HAS_QT:
    from PyQt6.QtCore import QObject, QThread, pyqtSlot

    class _MainThreadDispatcher(QObject):
        """Lives on the Qt main thread; runs queued overlay creation there."""

        requested = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.requested.connect(self._create, Qt.ConnectionType.QueuedConnection)

        @pyqtSlot()
        def _create(self) -> None:
            try:
                _create_overlay_on_gui_thread()
            except Exception:
                logger.debug("Screen overlay creation on main thread failed", exc_info=True)


def _create_overlay_on_gui_thread() -> Optional[Any]:
    global _OVERLAY_SINGLETON
    if _OVERLAY_SINGLETON is None:
        from distr.core.agent.tools.input.computer_use_live import get_annotation_bus

        overlay = ScreenAnnotationOverlay()
        bus = get_annotation_bus()
        bus.subscribe(overlay.push_snapshot)
        _OVERLAY_SINGLETON = overlay
        # Annotations added before the overlay existed (creation was queued) still show.
        try:
            existing = bus.list_annotations()
        except Exception:
            existing = []
        if existing:
            overlay.push_snapshot(existing)
    return _OVERLAY_SINGLETON


def _dispatcher_for_main_thread() -> Any:
    """Dispatcher whose thread affinity is the Qt main thread (safe to create from any thread)."""
    global _MAIN_THREAD_DISPATCHER
    with _DISPATCHER_LOCK:
        if _MAIN_THREAD_DISPATCHER is None:
            app = QApplication.instance()
            dispatcher = _MainThreadDispatcher()
            if dispatcher.thread() is not app.thread():
                dispatcher.moveToThread(app.thread())
            _MAIN_THREAD_DISPATCHER = dispatcher
        return _MAIN_THREAD_DISPATCHER


def ensure_screen_overlay() -> Optional[Any]:
    """Create and attach the singleton overlay to ScreenAnnotationBus if Qt GUI is active.

    Qt widgets (NSWindow on macOS) may only be created on the Qt main thread.
    Live desktop tools run on a background worker thread, so a call from any
    other thread queues the creation onto the main thread and returns.
    """
    if not _HAS_QT:
        return None
    app = QApplication.instance()
    if app is None:
        return None
    if _OVERLAY_SINGLETON is not None:
        return _OVERLAY_SINGLETON
    if QThread.currentThread() is app.thread():
        return _create_overlay_on_gui_thread()
    try:
        _dispatcher_for_main_thread().requested.emit()
    except Exception:
        logger.debug("Could not queue screen overlay creation onto the main thread", exc_info=True)
    return _OVERLAY_SINGLETON
