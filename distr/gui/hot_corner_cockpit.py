"""Cockpit helpers for the Development hot-corner desktop HUD.

Keeps vector iconography, background snapshot loading, workflow checkpoint
resolution, and direct native terminal toggling decoupled from the Qt widget.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from PySide6 import QtCore, QtGui

logger = logging.getLogger(__name__)


def load_desktop_checkpoints() -> list[dict[str, Any]]:
    """Return pending workflow approval checkpoints for inline desktop triage."""
    try:
        from distr.core.workflow.interactions import pending_interactions

        rows = pending_interactions() or []
        return [dict(row) for row in rows if isinstance(row, dict)]
    except Exception:
        logger.debug("Could not load pending workflow checkpoints", exc_info=True)
        return []


def resolve_desktop_checkpoint(token: str, action: str) -> dict[str, Any]:
    """Resolve a pending workflow checkpoint directly from the desktop sidebar."""
    from distr.core.workflow.interactions import resolve_interaction

    return resolve_interaction(token=token, action=action, source="desktop")


def toggle_desktop_project_terminal(project_id: int, currently_running: bool) -> dict[str, Any]:
    """Start or stop a project's startup terminals natively without browser bounce."""
    from distr.core.project_startup_terminals import (
        start_project_startup_terminals,
        stop_project_startup_terminals,
    )

    if currently_running:
        result = stop_project_startup_terminals(int(project_id), announce=False)
    else:
        result = start_project_startup_terminals(int(project_id), announce=False)
    return {
        "success": bool(getattr(result, "success", False)),
        "message": str(getattr(result, "message", "") or ""),
        "action": str(getattr(result, "action", "") or ""),
    }


def active_timer_thread(groups: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the most recently modified thread with a running timer, if any."""
    candidates: list[dict[str, Any]] = []
    for group in groups:
        project_name = str(group.get("name") or "")
        for thread in group.get("threads") or ():
            if thread.get("time_running"):
                candidates.append({**thread, "_project_name": project_name})
    if not candidates:
        return None
    candidates.sort(
        key=lambda item: (float(item.get("modified_at") or 0), int(item.get("chat_id") or 0)),
        reverse=True,
    )
    return candidates[0]


def cockpit_counts(
    groups: list[dict[str, Any]],
    proposals: list[dict[str, Any]],
    checkpoints: list[dict[str, Any]],
    is_background_fn: Callable[[Any], bool],
) -> dict[str, int]:
    """Compute live operational counts for nav badges and the footer pulse."""
    running_auto = 0
    running_all = 0
    seen_threads: set[int] = set()
    running_terminals = 0
    for group in groups:
        if group.get("terminal_running"):
            running_terminals += 1
        for thread in group.get("threads") or ():
            cid = int(thread.get("chat_id") or 0)
            if cid in seen_threads:
                continue
            seen_threads.add(cid)
            if thread.get("active"):
                running_all += 1
                if is_background_fn(thread.get("source_type")):
                    running_auto += 1
    return {
        "incoming": len(proposals),
        "automations": running_auto,
        "workflows": len(checkpoints),
        "terminals": running_terminals,
        "running_all": running_all,
    }


def vector_nav_icon(kind: str, color_hex: str = "#c8d0ea") -> QtGui.QIcon:
    """Paint crisp 16x16 (@2x Retina) vector icons for sidebar navigation."""
    pixmap = QtGui.QPixmap(32, 32)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(pixmap)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    pen = QtGui.QPen(QtGui.QColor(color_hex), 1.5)
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)

    if kind == "new_thread":
        painter.drawRoundedRect(QtCore.QRectF(2.5, 2.5, 11.0, 11.0), 2.5, 2.5)
        painter.drawLine(QtCore.QPointF(8.0, 5.2), QtCore.QPointF(8.0, 10.8))
        painter.drawLine(QtCore.QPointF(5.2, 8.0), QtCore.QPointF(10.8, 8.0))
    elif kind == "incoming":
        painter.drawRoundedRect(QtCore.QRectF(2.0, 3.0, 12.0, 10.0), 2.0, 2.0)
        painter.drawPolyline(QtGui.QPolygonF([
            QtCore.QPointF(2.5, 8.5),
            QtCore.QPointF(5.5, 8.5),
            QtCore.QPointF(6.5, 10.5),
            QtCore.QPointF(9.5, 10.5),
            QtCore.QPointF(10.5, 8.5),
            QtCore.QPointF(13.5, 8.5),
        ]))
    elif kind == "automations":
        painter.drawEllipse(QtCore.QPointF(8.0, 8.0), 3.0, 3.0)
        for angle_deg in (0, 60, 120, 180, 240, 300):
            painter.save()
            painter.translate(8.0, 8.0)
            painter.rotate(angle_deg)
            painter.drawLine(QtCore.QPointF(0.0, -4.5), QtCore.QPointF(0.0, -6.2))
            painter.restore()
    elif kind == "workflows":
        painter.drawEllipse(QtCore.QPointF(4.0, 4.0), 1.8, 1.8)
        painter.drawEllipse(QtCore.QPointF(12.0, 4.0), 1.8, 1.8)
        painter.drawEllipse(QtCore.QPointF(8.0, 12.0), 1.8, 1.8)
        painter.drawLine(QtCore.QPointF(4.0, 5.8), QtCore.QPointF(7.2, 10.4))
        painter.drawLine(QtCore.QPointF(12.0, 5.8), QtCore.QPointF(8.8, 10.4))
    elif kind == "terminals":
        painter.drawRoundedRect(QtCore.QRectF(2.0, 2.5, 12.0, 11.0), 2.0, 2.0)
        painter.drawPolyline(QtGui.QPolygonF([
            QtCore.QPointF(4.5, 6.0),
            QtCore.QPointF(7.0, 8.0),
            QtCore.QPointF(4.5, 10.0),
        ]))
        painter.drawLine(QtCore.QPointF(8.5, 10.0), QtCore.QPointF(11.5, 10.0))
    elif kind == "reports":
        painter.drawLine(QtCore.QPointF(2.5, 13.0), QtCore.QPointF(13.5, 13.0))
        painter.drawLine(QtCore.QPointF(4.5, 13.0), QtCore.QPointF(4.5, 8.5))
        painter.drawLine(QtCore.QPointF(8.0, 13.0), QtCore.QPointF(8.0, 4.5))
        painter.drawLine(QtCore.QPointF(11.5, 13.0), QtCore.QPointF(11.5, 6.5))
    elif kind == "pause":
        painter.setBrush(QtGui.QColor(color_hex))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QtCore.QRectF(4.0, 3.5, 2.8, 9.0), 1.0, 1.0)
        painter.drawRoundedRect(QtCore.QRectF(9.2, 3.5, 2.8, 9.0), 1.0, 1.0)
    elif kind == "play":
        painter.setBrush(QtGui.QColor(color_hex))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.drawPolygon(QtGui.QPolygonF([
            QtCore.QPointF(4.8, 3.2),
            QtCore.QPointF(12.6, 8.0),
            QtCore.QPointF(4.8, 12.8),
        ]))
    elif kind == "stop":
        painter.setBrush(QtGui.QColor(color_hex))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QtCore.QRectF(4.0, 4.0, 8.0, 8.0), 1.5, 1.5)
    elif kind == "archive":
        painter.drawRoundedRect(QtCore.QRectF(2.2, 3.0, 11.6, 3.0), 1.0, 1.0)
        painter.drawRoundedRect(QtCore.QRectF(3.2, 6.0, 9.6, 7.0), 1.0, 1.0)
        painter.drawLine(QtCore.QPointF(6.2, 9.0), QtCore.QPointF(9.8, 9.0))
    elif kind == "trash":
        painter.drawLine(QtCore.QPointF(3.0, 4.5), QtCore.QPointF(13.0, 4.5))
        painter.drawLine(QtCore.QPointF(6.0, 2.8), QtCore.QPointF(10.0, 2.8))
        painter.drawRoundedRect(QtCore.QRectF(4.2, 4.5, 7.6, 8.5), 1.0, 1.0)
        painter.drawLine(QtCore.QPointF(6.8, 6.8), QtCore.QPointF(6.8, 10.8))
        painter.drawLine(QtCore.QPointF(9.2, 6.8), QtCore.QPointF(9.2, 10.8))
    elif kind == "search":
        painter.drawEllipse(QtCore.QPointF(7.0, 7.0), 4.0, 4.0)
        painter.drawLine(QtCore.QPointF(10.2, 10.2), QtCore.QPointF(13.5, 13.5))
    else:
        painter.drawEllipse(QtCore.QPointF(8.0, 8.0), 4.0, 4.0)

    painter.end()
    return QtGui.QIcon(pixmap)
