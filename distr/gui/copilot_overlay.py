"""Click-through desktop Co-Pilot Overlay and Physical-Mouse Yield Detector.

Provides Skydive/Freefall-class visual co-pilot feedback on top of the desktop:
- Renders ``GUIDE_VERBS`` annotations (``point``, ``circle``, ``arrow``,
  ``highlight``) plus pre-gate click-target previews and on-screen text replies.
- Samples local backdrop luminance strictly from an already opted-in in-memory
  pinned-display frame (never initiating extra capture, persisting pixels, or
  transmitting them) to choose a high-contrast light plate/dark text or dark
  plate/light text while preserving semantic accent borders, with a safe
  high-contrast fallback for missing, stale, busy, or ambiguous frames.
- ``MouseYieldMonitor`` detects physical human mouse movement during an active
  agent run and immediately yields control by invoking ``on_yield`` and
  releasing ``desktop_acting_lease``.
- Imports cleanly in headless / test environments without requiring a display.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Callable, Mapping, Optional

import numpy as np

from distr.core.safety.acting_lease import desktop_acting_lease


_DARK_PLATE_BG = "#0f172a"
_DARK_PLATE_TEXT = "#f8fafc"
_LIGHT_PLATE_BG = "#ffffff"
_LIGHT_PLATE_TEXT = "#0f172a"

# Preserve semantic hue while keeping >= 3:1 UI component contrast on light plates.
_LIGHT_PLATE_SEMANTIC_BORDER: dict[str, str] = {
    "#f97316": "#c2410c",  # orange
    "#22d3ee": "#0e7490",  # cyan
    "#22c55e": "#15803d",  # green
    "#ef4444": "#b91c1c",  # red
    "#f59e0b": "#b45309",  # amber
    "#eab308": "#a16207",  # yellow
    "#3b82f6": "#1d4ed8",  # blue
    "#a855f7": "#7e22ce",  # purple
    "#f8fafc": "#334155",  # white -> slate on light plate
}


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = (hex_color or "").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return (15, 23, 42)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        return (15, 23, 42)


def _srgb_channel_linear(c8: float) -> float:
    c = max(0.0, min(1.0, c8 / 255.0))
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def relative_luminance_hex(hex_color: str) -> float:
    r, g, b = _hex_to_rgb(hex_color)
    return (
        0.2126 * _srgb_channel_linear(r)
        + 0.7152 * _srgb_channel_linear(g)
        + 0.0722 * _srgb_channel_linear(b)
    )


def wcag_contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Return WCAG 2.1 contrast ratio between two sRGB hex colors (1.0 to 21.0)."""
    l1 = relative_luminance_hex(fg_hex)
    l2 = relative_luminance_hex(bg_hex)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


@dataclass(frozen=True)
class OverlayContrastStyle:
    """Chosen plate/text/border styling for an on-screen annotation."""

    plate_bg: str
    plate_alpha: int
    text_color: str
    border_color: str
    mode: str  # light_plate | dark_plate | fallback_dark
    contrast_ratio: float


def choose_annotation_contrast(
    image: Any,
    *,
    norm_x: Optional[float],
    norm_y: Optional[float],
    captured_at: Optional[float] = None,
    now: Optional[float] = None,
    max_age_s: float = 5.0,
    semantic_color: str = "#f97316",
) -> OverlayContrastStyle:
    """Select light-plate/dark-text or dark-plate/light-text from an in-memory frame.

    Never captures, saves, or transmits pixels. Falls back safely to a high-contrast
    dark plate when the frame is missing, stale, out of bounds, busy, or mid-gray.
    """
    sem = (semantic_color or "#f97316").strip().lower()
    fallback = OverlayContrastStyle(
        plate_bg=_DARK_PLATE_BG,
        plate_alpha=242,
        text_color=_DARK_PLATE_TEXT,
        border_color=sem,
        mode="fallback_dark",
        contrast_ratio=wcag_contrast_ratio(_DARK_PLATE_TEXT, _DARK_PLATE_BG),
    )

    if image is None or norm_x is None or norm_y is None:
        return fallback
    if not (math.isfinite(norm_x) and math.isfinite(norm_y)) or not (0.0 <= norm_x <= 1.0 and 0.0 <= norm_y <= 1.0):
        return fallback
    if captured_at is not None:
        ts = time.monotonic() if now is None else float(now)
        if ts - float(captured_at) > max(0.1, float(max_age_s)):
            return fallback

    try:
        arr = np.asarray(image.convert("RGB"), dtype=np.float32) if hasattr(image, "convert") else np.asarray(image, dtype=np.float32)
    except Exception:
        return fallback
    if arr.ndim != 3 or arr.shape[0] < 2 or arr.shape[1] < 2 or arr.shape[2] < 3:
        return fallback

    h, w = arr.shape[0], arr.shape[1]
    cx = int(round(norm_x * (w - 1)))
    cy = int(round(norm_y * (h - 1)))
    rx = max(4, int(round(w * 0.06)))
    ry = max(4, int(round(h * 0.04)))
    x0, x1 = max(0, cx - rx), min(w, cx + rx + 1)
    y0, y1 = max(0, cy - ry), min(h, cy + ry + 1)
    patch = arr[y0:y1, x0:x1, :3] / 255.0
    if patch.size == 0:
        return fallback

    # Vectorized sRGB relative luminance
    lin = np.where(patch <= 0.03928, patch / 12.92, ((patch + 0.055) / 1.055) ** 2.4)
    lum = 0.2126 * lin[:, :, 0] + 0.7152 * lin[:, :, 1] + 0.0722 * lin[:, :, 2]
    l_mean = float(np.mean(lum))
    l_std = float(np.std(lum))

    # Busy / high-variance or mid-gray ambiguous backdrop -> safe high-contrast dark plate
    # Note: sRGB mid-gray (128,128,128) has WCAG relative luminance ~0.216.
    if l_std > 0.20 or (0.14 <= l_mean <= 0.50):
        return fallback

    if l_mean < 0.14:
        # Dark backdrop -> crisp light plate with dark text and light-plate-legible semantic border
        light_border = _LIGHT_PLATE_SEMANTIC_BORDER.get(sem, sem)
        if wcag_contrast_ratio(light_border, _LIGHT_PLATE_BG) < 3.0:
            light_border = "#334155"
        return OverlayContrastStyle(
            plate_bg=_LIGHT_PLATE_BG,
            plate_alpha=240,
            text_color=_LIGHT_PLATE_TEXT,
            border_color=light_border,
            mode="light_plate",
            contrast_ratio=wcag_contrast_ratio(_LIGHT_PLATE_TEXT, _LIGHT_PLATE_BG),
        )

    # Light backdrop (l_mean > 0.65) -> dark plate with light text
    dark_border = sem if wcag_contrast_ratio(sem, _DARK_PLATE_BG) >= 3.0 else "#f8fafc"
    return OverlayContrastStyle(
        plate_bg=_DARK_PLATE_BG,
        plate_alpha=236,
        text_color=_DARK_PLATE_TEXT,
        border_color=dark_border,
        mode="dark_plate",
        contrast_ratio=wcag_contrast_ratio(_DARK_PLATE_TEXT, _DARK_PLATE_BG),
    )


@dataclass(frozen=True)
class OverlayAnnotation:
    kind: str  # point | circle | arrow | highlight | target_preview | text_reply
    x: int
    y: int
    w: int = 0
    h: int = 0
    x2: int = 0
    y2: int = 0
    label: str = ""
    color: str = "#f97316"
    expires_at: float = 0.0
    bg_color: str = _DARK_PLATE_BG
    bg_alpha: int = 240
    text_color: str = _DARK_PLATE_TEXT
    contrast_mode: str = "fallback_dark"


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


class AgentCursorState:
    """Drawn agent cursor for Decisions Live (visual only, never an OS cursor).

    The overlay paints a pointer glyph with a soft glow ring. spawn places it
    at the centre-screen anchor, glide_to animates it along an eased arc to an
    action target, pulse draws a click ripple, and hide removes it when
    the Live session stops or yields. Positions are global desktop points.
    Thread-safe: the runtime updates it from its worker thread while Qt paints.
    """

    GLIDE_MIN_S = 0.22
    GLIDE_MAX_S = 0.55
    PULSE_S = 0.45

    def __init__(self) -> None:
        import threading
        self._lock = threading.Lock()
        self._visible = False
        self._pos: tuple[float, float] = (0.0, 0.0)
        self._flight: Optional[tuple[tuple[float, float], tuple[float, float], tuple[float, float], float, float]] = None
        self._pulse_at: Optional[float] = None
        self._pulse_kind: str = "click"
        self._anchor: tuple[float, float] = (0.0, 0.0)

    @staticmethod
    def _now(now: Optional[float]) -> float:
        return time.monotonic() if now is None else float(now)

    def spawn(self, anchor_xy: tuple[float, float], *, now: Optional[float] = None) -> None:
        with self._lock:
            self._anchor = (float(anchor_xy[0]), float(anchor_xy[1]))
            self._pos = self._anchor
            self._flight = None
            self._pulse_at = None
            self._visible = True

    def glide_to(self, x: float, y: float, *, now: Optional[float] = None, duration_s: Optional[float] = None) -> float:
        """Start an eased arc flight to (x, y). Returns the flight duration in seconds."""
        t = self._now(now)
        with self._lock:
            start = self._position_locked(t)
            end = (float(x), float(y))
            if not self._visible:
                self._pos = start = end
                self._visible = True
            d = math.hypot(end[0] - start[0], end[1] - start[1])
            dur = duration_s if duration_s is not None else min(self.GLIDE_MAX_S, max(self.GLIDE_MIN_S, d / 1800.0))
            if d < 1.0:
                dur = 0.0
            dx, dy = end[0] - start[0], end[1] - start[1]
            n = (-dy / d, dx / d) if d > 0 else (0.0, -1.0)
            if n[1] > 0 or (n[1] == 0 and n[0] > 0):
                n = (-n[0], -n[1])  # arc lifts upward, like FreeFall's buddy flight
            lift = min(120.0, d * 0.18)
            ctrl = ((start[0] + end[0]) / 2 + n[0] * lift, (start[1] + end[1]) / 2 + n[1] * lift)
            self._pos = start
            self._flight = (start, ctrl, end, t, dur) if dur > 0 else None
            if dur <= 0:
                self._pos = end
            return dur

    def pulse(self, kind: str = "click", *, now: Optional[float] = None) -> None:
        with self._lock:
            self._pulse_at = self._now(now)
            self._pulse_kind = kind

    def hide(self) -> None:
        with self._lock:
            self._visible = False
            self._flight = None
            self._pulse_at = None

    def _position_locked(self, t: float) -> tuple[float, float]:
        if self._flight is None:
            return self._pos
        start, ctrl, end, t0, dur = self._flight
        u = 1.0 if dur <= 0 else max(0.0, min(1.0, (t - t0) / dur))
        e = u * u * (3 - 2 * u)  # smoothstep easing
        x = (1 - e) ** 2 * start[0] + 2 * (1 - e) * e * ctrl[0] + e ** 2 * end[0]
        y = (1 - e) ** 2 * start[1] + 2 * (1 - e) * e * ctrl[1] + e ** 2 * end[1]
        if u >= 1.0:
            self._pos = end
            self._flight = None
            return end
        return (x, y)

    def snapshot(self, *, now: Optional[float] = None) -> dict[str, Any]:
        t = self._now(now)
        with self._lock:
            pos = self._position_locked(t)
            pulse = None
            if self._pulse_at is not None:
                age = t - self._pulse_at
                if 0 <= age <= self.PULSE_S:
                    pulse = (age / self.PULSE_S, self._pulse_kind)
                else:
                    self._pulse_at = None
            return {
                "visible": self._visible,
                "x": pos[0],
                "y": pos[1],
                "moving": self._flight is not None,
                "pulse": pulse,
                "anchor": self._anchor,
            }

    @property
    def visible(self) -> bool:
        return bool(self.snapshot()["visible"])


class CopilotAnnotationState:
    """Headless-safe annotation state store driving the transparent PyQt6 overlay."""

    def __init__(self, *, default_ttl_s: float = 4.0, backdrop_max_age_s: float = 5.0) -> None:
        self.default_ttl_s = max(0.5, float(default_ttl_s))
        self.backdrop_max_age_s = max(0.5, float(backdrop_max_age_s))
        self._items: list[OverlayAnnotation] = []
        self._backdrop_image: Any = None
        self._backdrop_bounds: Optional[dict[str, int]] = None
        self._backdrop_captured_at: Optional[float] = None
        self.agent_cursor = AgentCursorState()

    def update_backdrop_frame(
        self,
        image: Any,
        *,
        display_bounds: Optional[Mapping[str, int]] = None,
        captured_at: Optional[float] = None,
    ) -> None:
        """Store an in-memory reference to the latest already-opted-in pinned-display frame."""
        self._backdrop_image = image
        self._backdrop_captured_at = time.monotonic() if captured_at is None else float(captured_at)
        if display_bounds:
            self._backdrop_bounds = {
                "x": int(display_bounds.get("x", 0)),
                "y": int(display_bounds.get("y", 0)),
                "width": max(1, int(display_bounds.get("width", 1))),
                "height": max(1, int(display_bounds.get("height", 1))),
            }
        else:
            self._backdrop_bounds = None

    def _resolve_norm_for_xy(self, x: int, y: int) -> tuple[Optional[float], Optional[float]]:
        b = self._backdrop_bounds
        if b is None:
            return (None, None)
        lx = x - b["x"]
        ly = y - b["y"]
        if not (0 <= lx < b["width"] and 0 <= ly < b["height"]):
            return (None, None)
        return (lx / float(max(1, b["width"] - 1)), ly / float(max(1, b["height"] - 1)))

    def _style_for(
        self,
        x: int,
        y: int,
        *,
        norm_x: Optional[float] = None,
        norm_y: Optional[float] = None,
        semantic_color: str = "#f97316",
        now: Optional[float] = None,
    ) -> OverlayContrastStyle:
        if norm_x is None or norm_y is None:
            norm_x, norm_y = self._resolve_norm_for_xy(x, y)
        return choose_annotation_contrast(
            self._backdrop_image,
            norm_x=norm_x,
            norm_y=norm_y,
            captured_at=self._backdrop_captured_at,
            now=now,
            max_age_s=self.backdrop_max_age_s,
            semantic_color=semantic_color,
        )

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
                bg_color=item.bg_color,
                bg_alpha=item.bg_alpha,
                text_color=item.text_color,
                contrast_mode=item.contrast_mode,
            )
        )

    def show_target_preview(
        self,
        x: int,
        y: int,
        label: str = "",
        *,
        ttl_s: float = 2.0,
        semantic_color: str = "#f97316",
        now: Optional[float] = None,
    ) -> OverlayAnnotation:
        """Show where an action will land *while* SafetyGate is still deciding."""
        style = self._style_for(int(x), int(y), semantic_color=semantic_color, now=now)
        ann = OverlayAnnotation(
            kind="target_preview",
            x=int(x),
            y=int(y),
            label=label,
            color=style.border_color,
            expires_at=(time.monotonic() if now is None else now) + max(0.2, ttl_s),
            bg_color=style.plate_bg,
            bg_alpha=style.plate_alpha,
            text_color=style.text_color,
            contrast_mode=style.mode,
        )
        self.add(ann)
        return ann

    def show_text_reply(
        self,
        x: int,
        y: int,
        label: str,
        *,
        norm_x: Optional[float] = None,
        norm_y: Optional[float] = None,
        semantic_color: str = "#22d3ee",
        ttl_s: float = 4.0,
        now: Optional[float] = None,
    ) -> OverlayAnnotation:
        """Show a contrast-adapted plated on-screen text reply over the pinned display."""
        style = self._style_for(int(x), int(y), norm_x=norm_x, norm_y=norm_y, semantic_color=semantic_color, now=now)
        ann = OverlayAnnotation(
            kind="text_reply",
            x=int(x),
            y=int(y),
            label=str(label or ""),
            color=style.border_color,
            expires_at=(time.monotonic() if now is None else now) + max(0.2, ttl_s),
            bg_color=style.plate_bg,
            bg_alpha=style.plate_alpha,
            text_color=style.text_color,
            contrast_mode=style.mode,
        )
        self.add(ann)
        return ann

    def active(self, *, now: float | None = None) -> list[OverlayAnnotation]:
        ts = time.monotonic() if now is None else now
        self._items = [it for it in self._items if it.expires_at > ts]
        return list(self._items)

    def clear(self, *, clear_backdrop: bool = True) -> None:
        self._items.clear()
        if clear_backdrop:
            self._backdrop_image = None
            self._backdrop_bounds = None
            self._backdrop_captured_at = None


def create_qt_copilot_overlay(
    state: CopilotAnnotationState,
    *,
    display_bounds: Optional[Mapping[str, int]] = None,
):
    """Create a transparent click-through PyQt6 overlay bound to ``display_bounds`` (or primary screen)."""
    from PyQt6.QtCore import QRect, QRectF, Qt, QTimer
    from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPen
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
            self._origin_x = 0
            self._origin_y = 0
            if display_bounds:
                bx = int(display_bounds.get("x", 0))
                by = int(display_bounds.get("y", 0))
                bw = max(1, int(display_bounds.get("width", 1)))
                bh = max(1, int(display_bounds.get("height", 1)))
                self._origin_x = bx
                self._origin_y = by
                self.setGeometry(QRect(bx, by, bw, bh))
            else:
                screen = QApplication.primaryScreen()
                if screen is not None:
                    geo = screen.geometry()
                    self._origin_x = int(geo.x())
                    self._origin_y = int(geo.y())
                    self.setGeometry(geo)
            self._timer = QTimer(self)
            self._timer.setInterval(16)
            self._timer.timeout.connect(self.update)
            self._timer.start()

        def paintEvent(self, _event) -> None:
            items = state.active()
            cursor = state.agent_cursor.snapshot()
            if not items and not cursor["visible"]:
                return
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if cursor["visible"]:
                self._paint_agent_cursor(painter, cursor)
            if not items:
                painter.end()
                return
            painter.setFont(QFont("Quicksand", 12, QFont.Weight.DemiBold))
            fm = painter.fontMetrics()
            max_w = max(1, self.width())
            max_h = max(1, self.height())
            ox, oy = self._origin_x, self._origin_y
            for it in items:
                lx = it.x - ox
                ly = it.y - oy
                lx2 = it.x2 - ox
                ly2 = it.y2 - oy
                border_color = QColor(it.color)
                pen = QPen(border_color, 2.5)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                if it.kind in ("point", "target_preview"):
                    r = 16 if it.kind == "target_preview" else 12
                    painter.drawEllipse(lx - r, ly - r, r * 2, r * 2)
                    painter.drawEllipse(lx - 3, ly - 3, 6, 6)
                elif it.kind == "circle":
                    r = max(20, it.w // 2 if it.w > 0 else 28)
                    painter.drawEllipse(lx - r, ly - r, r * 2, r * 2)
                elif it.kind == "highlight":
                    fill = QColor(border_color)
                    fill.setAlpha(48)
                    painter.fillRect(lx, ly, max(24, it.w), max(24, it.h), fill)
                    painter.drawRoundedRect(lx, ly, max(24, it.w), max(24, it.h), 8, 8)
                elif it.kind == "arrow":
                    painter.drawLine(lx, ly, lx2, ly2)

                if it.label:
                    text_rect = fm.boundingRect(it.label)
                    pad_x, pad_y = 10, 6
                    plate_w = min(max_w - 16, text_rect.width() + pad_x * 2)
                    plate_h = text_rect.height() + pad_y * 2
                    px = lx + (20 if it.kind != "text_reply" else 0)
                    py = ly - (plate_h // 2 if it.kind != "text_reply" else 0)
                    # Clamp strictly inside selected display viewport so text/plate never clips at edges
                    px = max(8, min(px, max_w - plate_w - 8))
                    py = max(8, min(py, max_h - plate_h - 8))
                    plate = QRectF(px, py, plate_w, plate_h)
                    bg = QColor(it.bg_color)
                    bg.setAlpha(max(0, min(255, int(it.bg_alpha))))
                    painter.setBrush(QBrush(bg))
                    painter.setPen(QPen(border_color, 2.0))
                    painter.drawRoundedRect(plate, 8.0, 8.0)
                    painter.setPen(QPen(QColor(it.text_color)))
                    painter.drawText(plate, Qt.AlignmentFlag.AlignCenter, it.label)
            painter.end()

        def _paint_agent_cursor(self, painter, cursor) -> None:
            from PyQt6.QtCore import QPointF
            from PyQt6.QtGui import QPainterPath, QPolygonF, QRadialGradient

            cx = float(cursor["x"]) - self._origin_x
            cy = float(cursor["y"]) - self._origin_y
            accent = QColor("#22d3ee")

            pulse = cursor.get("pulse")
            if pulse is not None:
                frac, kind = pulse
                radius = 10.0 + 30.0 * frac
                ring = QColor("#f97316" if kind != "right_click" else "#a855f7")
                ring.setAlpha(int(230 * (1.0 - frac)))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(ring, 3.0))
                painter.drawEllipse(QPointF(cx, cy), radius, radius)
                if kind == "double_click":
                    painter.drawEllipse(QPointF(cx, cy), radius * 0.6, radius * 0.6)

            glow = QRadialGradient(QPointF(cx, cy), 26.0)
            g0 = QColor(accent); g0.setAlpha(110)
            g1 = QColor(accent); g1.setAlpha(0)
            glow.setColorAt(0.0, g0)
            glow.setColorAt(1.0, g1)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(glow))
            painter.drawEllipse(QPointF(cx, cy), 26.0, 26.0)
            ring = QColor(accent); ring.setAlpha(220)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ring, 2.0))
            painter.drawEllipse(QPointF(cx, cy), 15.0, 15.0)

            pts = [(0, 0), (0, 19), (4.6, 14.6), (7.8, 21.5), (10.8, 20.2), (7.6, 13.4), (14, 13.2)]
            poly = QPolygonF([QPointF(cx + px, cy + py) for px, py in pts])
            path = QPainterPath()
            path.addPolygon(poly)
            path.closeSubpath()
            painter.setPen(QPen(QColor("#0b1020"), 1.6))
            painter.setBrush(QBrush(QColor("#ffffff")))
            painter.drawPath(path)

    return _CopilotOverlayWidget()



# ---------------------------------------------------------------------------
# Decisions Live caption pill: shows streamed model reply text (transcript_model)
# near the bottom-centre of the primary screen, then fades away.
# ---------------------------------------------------------------------------

LIVE_CAPTION_MAX_WIDTH = 680
LIVE_CAPTION_MAX_LINES = 3
LIVE_CAPTION_LINGER_MS = 5000
LIVE_CAPTION_FADE_MS = 450
LIVE_CAPTION_BOTTOM_MARGIN = 72


def join_live_caption_text(buffer: str) -> str:
    """Collapse streamed chunk whitespace so words never run together or double-space."""
    return " ".join(str(buffer or "").split())


def create_qt_live_caption(max_width: int = LIVE_CAPTION_MAX_WIDTH):
    """Create the click-through, non-activating Live caption pill (call on the Qt main thread)."""
    from PyQt6.QtCore import QRect, QRectF, Qt, QTimer, QPropertyAnimation, QEasingCurve
    from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QBrush
    from PyQt6.QtWidgets import QApplication, QWidget

    class _LiveCaptionPill(QWidget):
        def __init__(self) -> None:
            super().__init__(None)
            self.setObjectName("liveCaptionPill")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._text = ""
            self._lines: list[str] = []
            self._max_width = int(max_width)
            self._font = QFont("Quicksand", 15, QFont.Weight.DemiBold)
            self._linger = QTimer(self)
            self._linger.setSingleShot(True)
            self._linger.setInterval(LIVE_CAPTION_LINGER_MS)
            self._linger.timeout.connect(self._start_fade)
            self._fade = QPropertyAnimation(self, b"windowOpacity", self)
            self._fade.setDuration(LIVE_CAPTION_FADE_MS)
            self._fade.setStartValue(1.0)
            self._fade.setEndValue(0.0)
            self._fade.setEasingCurve(QEasingCurve.Type.InOutQuad)
            self._fade.finished.connect(self._after_fade)

        # -- public (main thread only) --
        def text(self) -> str:
            return self._text

        def lines(self) -> list[str]:
            return list(self._lines)

        def show_caption(self, text: str) -> None:
            text = join_live_caption_text(text)
            if not text:
                return
            self._fade.stop()
            self.setWindowOpacity(1.0)
            self._text = text
            self._relayout()
            if not self.isVisible():
                self.show()
            self.raise_()
            self.update()
            self._linger.start()

        def hide_caption(self) -> None:
            self._linger.stop()
            self._fade.stop()
            self._text = ""
            self._lines = []
            self.hide()
            self.setWindowOpacity(1.0)

        # -- internals --
        def _start_fade(self) -> None:
            if not self.isVisible():
                return
            self._fade.stop()
            self._fade.setStartValue(float(self.windowOpacity()))
            self._fade.start()

        def _after_fade(self) -> None:
            self.hide_caption()

        def _wrap(self, text: str, width: int) -> list[str]:
            fm = QFontMetrics(self._font)
            lines: list[str] = []
            current = ""
            for word in text.split():
                trial = word if not current else current + " " + word
                if fm.horizontalAdvance(trial) <= width:
                    current = trial
                    continue
                if current:
                    lines.append(current)
                while fm.horizontalAdvance(word) > width and len(word) > 1:
                    cut = len(word)
                    while cut > 1 and fm.horizontalAdvance(word[:cut]) > width:
                        cut -= 1
                    lines.append(word[:cut])
                    word = word[cut:]
                current = word
            if current:
                lines.append(current)
            return lines

        def _relayout(self) -> None:
            fm = QFontMetrics(self._font)
            pad_x, pad_y = 22, 12
            screen = QApplication.primaryScreen()
            geo = screen.availableGeometry() if screen is not None else QRect(0, 0, 1440, 900)
            max_w = min(self._max_width, max(160, geo.width() - 32))
            text_w = max_w - pad_x * 2
            lines = self._wrap(self._text, text_w)
            if len(lines) > LIVE_CAPTION_MAX_LINES:
                # Keep the newest words; mark the trimmed start.
                lines = lines[-LIVE_CAPTION_MAX_LINES:]
                lines[0] = "\u2026 " + lines[0]
                while fm.horizontalAdvance(lines[0]) > text_w and len(lines[0]) > 3:
                    lines[0] = "\u2026 " + lines[0][3:].lstrip()
            self._lines = lines
            widest = max((fm.horizontalAdvance(ln) for ln in lines), default=0)
            w = min(max_w, widest + pad_x * 2)
            h = fm.height() * max(1, len(lines)) + pad_y * 2
            x = geo.x() + (geo.width() - w) // 2
            y = geo.y() + geo.height() - h - LIVE_CAPTION_BOTTOM_MARGIN
            self.setGeometry(QRect(int(x), int(y), int(w), int(h)))

        def paintEvent(self, _event) -> None:
            if not self._lines:
                return
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
            radius = min(rect.height() / 2.0, 22.0)
            bg = QColor("#0b1020")
            bg.setAlpha(232)
            painter.setBrush(QBrush(bg))
            border = QColor("#f97316")
            border.setAlpha(170)
            painter.setPen(QPen(border, 1.4))
            painter.drawRoundedRect(rect, radius, radius)
            painter.setFont(self._font)
            painter.setPen(QPen(QColor("#f8fafc")))
            fm = QFontMetrics(self._font)
            pad_y = 12
            for i, ln in enumerate(self._lines):
                line_rect = QRectF(rect.left(), rect.top() + pad_y - 1 + i * fm.height(), rect.width(), fm.height())
                painter.drawText(line_rect, Qt.AlignmentFlag.AlignCenter, ln)
            painter.end()

    return _LiveCaptionPill()
