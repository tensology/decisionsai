"""Click-through desktop Co-Pilot Overlay and Physical-Mouse Yield Detector.

Provides Skydive/Freefall-class visual co-pilot feedback on top of the desktop:
- Renders ``GUIDE_VERBS`` annotations (``point``, ``circle``, ``arrow``,
  ``highlight``) plus pre-gate click-target previews *while* ``SafetyGate``
  decides (cutting perceived pointer latency by ~400 ms).
- ``MouseYieldMonitor`` detects physical human mouse movement during an active
  agent run and immediately yields control by invoking ``on_yield`` and
  releasing ``desktop_acting_lease``.
- Imports cleanly in headless / test environments without requiring a display.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Callable

from distr.core.safety.acting_lease import desktop_acting_lease


@dataclass(frozen=True)
class OverlayAnnotation:
    kind: str  # point | circle | arrow | highlight | target_preview
    x: int
    y: int
    w: int = 0
    h: int = 0
    x2: int = 0
    y2: int = 0
    label: str = ""
    color: str = "#f97316"
    expires_at: float = 0.0


class MouseYieldMonitor:
    """Detects human physical mouse override and yields agent control immediately."""

    def __init__(
        self,
        *,
        threshold_px: float = 28.0,
        grace_after_injected_s: float = 0.25,
        on_yield: Callable[[str], None] | None = None,
    ) -> None:
        self.threshold_px = max(4.0, float(threshold_px))
        self.grace_after_injected_s = max(0.0, float(grace_after_injected_s))
        self.on_yield = on_yield
        self._last_injected_xy: tuple[int, int] | None = None
        self._last_injected_t: float = 0.0
        self._baseline_xy: tuple[int, int] | None = None
        self.yielded: bool = False

    def reset(self, *, current_xy: tuple[int, int] | None = None) -> None:
        self.yielded = False
        self._baseline_xy = current_xy
        self._last_injected_xy = None
        self._last_injected_t = 0.0

    def note_injected_move(self, x: int, y: int, *, now: float | None = None) -> None:
        """Record a cursor move initiated by DecisionsAI so it is not mistaken for the user."""
        ts = time.monotonic() if now is None else now
        self._last_injected_xy = (int(x), int(y))
        self._baseline_xy = (int(x), int(y))
        self._last_injected_t = ts

    def observe_pointer(self, x: int, y: int, *, now: float | None = None) -> bool:
        """Observe physical pointer position; return True if human override triggered."""
        ts = time.monotonic() if now is None else now
        pt = (int(x), int(y))
        if self._baseline_xy is None:
            self._baseline_xy = pt
            return False
        if self._last_injected_xy is not None and (ts - self._last_injected_t) <= self.grace_after_injected_s:
            if math.hypot(pt[0] - self._last_injected_xy[0], pt[1] - self._last_injected_xy[1]) <= self.threshold_px:
                self._baseline_xy = pt
                return False
        dist = math.hypot(pt[0] - self._baseline_xy[0], pt[1] - self._baseline_xy[1])
        if dist >= self.threshold_px:
            self.yielded = True
            desktop_acting_lease.force_release(reason="physical_mouse_override")
            if callable(self.on_yield):
                self.on_yield(f"physical_mouse_override:{int(dist)}px")
            return True
        return False


class CopilotAnnotationState:
    """Headless-safe annotation state store driving the transparent PyQt6 overlay."""

    def __init__(self, *, default_ttl_s: float = 4.0) -> None:
        self.default_ttl_s = max(0.5, float(default_ttl_s))
        self._items: list[OverlayAnnotation] = []

    def add(self, item: OverlayAnnotation) -> None:
        exp = item.expires_at if item.expires_at > 0 else (time.monotonic() + self.default_ttl_s)
        self._items.append(
            OverlayAnnotation(
                kind=item.kind,
                x=item.x,
                y=item.y,
                w=item.w,
                h=item.h,
                x2=item.x2,
                y2=item.y2,
                label=item.label,
                color=item.color,
                expires_at=exp,
            )
        )

    def show_target_preview(self, x: int, y: int, label: str = "", *, ttl_s: float = 2.0) -> None:
        """Show where an action will land *while* SafetyGate is still deciding."""
        self.add(
            OverlayAnnotation(
                kind="target_preview",
                x=int(x),
                y=int(y),
                label=label,
                color="#f97316",
                expires_at=time.monotonic() + max(0.2, ttl_s),
            )
        )

    def active(self, *, now: float | None = None) -> list[OverlayAnnotation]:
        ts = time.monotonic() if now is None else now
        self._items = [it for it in self._items if it.expires_at > ts]
        return list(self._items)

    def clear(self) -> None:
        self._items.clear()


def create_qt_copilot_overlay(state: CopilotAnnotationState):
    """Create a transparent click-through PyQt6 fullscreen overlay bound to ``state``."""
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtGui import QColor, QFont, QPainter, QPen
    from PyQt6.QtWidgets import QApplication, QWidget

    class _CopilotOverlayWidget(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowTransparentForInput
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            screen = QApplication.primaryScreen()
            if screen is not None:
                self.setGeometry(screen.virtualGeometry())
            self._timer = QTimer(self)
            self._timer.setInterval(80)
            self._timer.timeout.connect(self.update)
            self._timer.start()

        def paintEvent(self, _event) -> None:
            items = state.active()
            if not items:
                return
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setFont(QFont("Quicksand", 12, QFont.Weight.DemiBold))
            for it in items:
                color = QColor(it.color)
                pen = QPen(color, 3)
                painter.setPen(pen)
                if it.kind in ("point", "target_preview"):
                    r = 16 if it.kind == "target_preview" else 12
                    painter.drawEllipse(it.x - r, it.y - r, r * 2, r * 2)
                    painter.drawEllipse(it.x - 3, it.y - 3, 6, 6)
                elif it.kind == "circle":
                    r = max(20, it.w // 2 if it.w > 0 else 28)
                    painter.drawEllipse(it.x - r, it.y - r, r * 2, r * 2)
                elif it.kind == "highlight":
                    painter.fillRect(it.x, it.y, max(24, it.w), max(24, it.h), QColor(249, 115, 22, 48))
                    painter.drawRoundedRect(it.x, it.y, max(24, it.w), max(24, it.h), 8, 8)
                elif it.kind == "arrow":
                    painter.drawLine(it.x, it.y, it.x2, it.y2)
                if it.label:
                    painter.drawText(it.x + 20, it.y - 10, it.label)
            painter.end()

    return _CopilotOverlayWidget()
