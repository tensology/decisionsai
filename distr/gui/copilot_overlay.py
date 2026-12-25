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
import re
import time
from typing import Any, Callable, Mapping, Optional

import numpy as np

from distr.core.safety.acting_lease import desktop_acting_lease


_DARK_PLATE_BG = "#0f172a"
_DARK_PLATE_TEXT = "#f8fafc"
_LIGHT_PLATE_BG = "#ffffff"
_LIGHT_PLATE_TEXT = "#0f172a"
AGENT_CURSOR_RING_COLOR = "#22c55e"
AGENT_CURSOR_FILL_COLOR = "#0b0f19"
AGENT_CURSOR_STROKE_COLOR = "#ffffff"
OVERLAY_CARD_FONT_PT = 16
LIVE_CAPTION_FONT_PT = 23
LIVE_CAPTION_CARD_TITLE_PT = 18
LIVE_CAPTION_CARD_BODY_PT = 16

_NAMED_SEMANTIC_COLORS: dict[str, str] = {
    "orange": "#f97316",
    "cyan": "#22d3ee",
    "teal": "#14b8a6",
    "mint": "#34d399",
    "green": "#22c55e",
    "lime": "#84cc16",
    "red": "#ef4444",
    "amber": "#f59e0b",
    "yellow": "#eab308",
    "blue": "#3b82f6",
    "indigo": "#6366f1",
    "purple": "#a855f7",
    "violet": "#8b5cf6",
    "pink": "#ec4899",
    "magenta": "#ec4899",
    "white": "#f8fafc",
    "gray": "#94a3b8",
    "grey": "#94a3b8",
    "black": "#334155",
}

# Preserve semantic hue while keeping >= 3:1 UI component contrast on light plates.
_LIGHT_PLATE_SEMANTIC_BORDER: dict[str, str] = {
    "#f97316": "#c2410c",  # orange
    "#22d3ee": "#0e7490",  # cyan
    "#14b8a6": "#0f766e",  # teal
    "#34d399": "#047857",  # mint
    "#22c55e": "#15803d",  # green
    "#84cc16": "#4d7c0f",  # lime
    "#ef4444": "#b91c1c",  # red
    "#f59e0b": "#b45309",  # amber
    "#eab308": "#a16207",  # yellow
    "#3b82f6": "#1d4ed8",  # blue
    "#6366f1": "#4338ca",  # indigo
    "#a855f7": "#7e22ce",  # purple
    "#8b5cf6": "#6d28d9",  # violet
    "#ec4899": "#be185d",  # pink
    "#f8fafc": "#334155",  # white -> slate on light plate
}


def normalize_semantic_color(color: str, default: str = "#f97316") -> str:
    raw = (color or default).strip().lower()
    if not raw:
        return default
    if raw in _NAMED_SEMANTIC_COLORS:
        return _NAMED_SEMANTIC_COLORS[raw]
    if raw.startswith("#"):
        h = raw[1:]
        if len(h) == 3 and all(c in "0123456789abcdef" for c in h):
            return "#" + "".join(c * 2 for c in h)
        if len(h) in (6, 8) and all(c in "0123456789abcdef" for c in h):
            return "#" + h[:6]
    return default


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
    sem = normalize_semantic_color(semantic_color or "#f97316", default="#f97316")
    fallback = OverlayContrastStyle(
        plate_bg=_DARK_PLATE_BG,
        plate_alpha=252,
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
            plate_alpha=252,
            text_color=_LIGHT_PLATE_TEXT,
            border_color=light_border,
            mode="light_plate",
            contrast_ratio=wcag_contrast_ratio(_LIGHT_PLATE_TEXT, _LIGHT_PLATE_BG),
        )

    # Light backdrop (l_mean > 0.50) -> solid dark plate with white text
    dark_border = sem if wcag_contrast_ratio(sem, _DARK_PLATE_BG) >= 3.0 else "#f8fafc"
    return OverlayContrastStyle(
        plate_bg=_DARK_PLATE_BG,
        plate_alpha=252,
        text_color=_DARK_PLATE_TEXT,
        border_color=dark_border,
        mode="dark_plate",
        contrast_ratio=wcag_contrast_ratio(_DARK_PLATE_TEXT, _DARK_PLATE_BG),
    )


@dataclass(frozen=True)
class OverlayAnnotation:
    kind: str  # point | circle | arrow | highlight | box | step | card | target_preview | text_reply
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
    annotation_id: str = ""
    step_num: int = 0
    stroke_color: str = ""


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
    IDLE_HIDE_S = 2.0
    FADE_OUT_S = 0.45

    def __init__(self) -> None:
        import threading
        self._lock = threading.Lock()
        self._visible = False
        self._pos: tuple[float, float] = (0.0, 0.0)
        self._flight: Optional[tuple[tuple[float, float], tuple[float, float], tuple[float, float], float, float]] = None
        self._pulse_at: Optional[float] = None
        self._pulse_kind: str = "click"
        self._anchor: tuple[float, float] = (0.0, 0.0)
        self._last_activity_t: float = 0.0
        self._predictive_lock: Optional[dict[str, Any]] = None

    @staticmethod
    def _now(now: Optional[float]) -> float:
        return time.monotonic() if now is None else float(now)

    def spawn(self, anchor_xy: tuple[float, float], *, now: Optional[float] = None) -> None:
        t = self._now(now)
        with self._lock:
            self._anchor = (float(anchor_xy[0]), float(anchor_xy[1]))
            self._pos = self._anchor
            self._flight = None
            self._pulse_at = None
            self._last_activity_t = t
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
            self._last_activity_t = t + max(0.0, dur)
            return dur

    def pulse(self, kind: str = "click", *, now: Optional[float] = None) -> None:
        t = self._now(now)
        with self._lock:
            self._pulse_at = t
            self._pulse_kind = kind
            self._last_activity_t = max(self._last_activity_t, t + self.PULSE_S)

    def set_predictive_lock(
        self,
        x: float,
        y: float,
        *,
        label: str = "",
        ttl_s: float = 1.4,
        duration_s: float = 0.14,
        now: Optional[float] = None,
    ) -> float:
        """Glide the translucent buddy cursor to a mid-sentence pre-grounded target without clicking."""
        t = self._now(now)
        dur = self.glide_to(x, y, now=t, duration_s=duration_s)
        with self._lock:
            self._predictive_lock = {
                "x": float(x),
                "y": float(y),
                "label": str(label or "").strip()[:48],
                "expires_at": t + max(0.3, float(ttl_s)),
            }
        return dur

    def clear_predictive_lock(self) -> None:
        with self._lock:
            self._predictive_lock = None

    def hide(self) -> None:
        with self._lock:
            self._visible = False
            self._flight = None
            self._pulse_at = None
            self._predictive_lock = None
            self._last_activity_t = 0.0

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
            opacity = 1.0
            if self._visible and self._flight is None and pulse is None and self._last_activity_t > 0.0:
                idle = t - self._last_activity_t
                if idle >= self.IDLE_HIDE_S + self.FADE_OUT_S:
                    self._visible = False
                    opacity = 0.0
                elif idle > self.IDLE_HIDE_S:
                    opacity = max(0.0, min(1.0, 1.0 - (idle - self.IDLE_HIDE_S) / self.FADE_OUT_S))
            pred = self._predictive_lock
            if pred is not None and t >= float(pred.get("expires_at") or 0.0):
                self._predictive_lock = None
                pred = None
            return {
                "visible": self._visible,
                "opacity": opacity if self._visible else 0.0,
                "x": pos[0],
                "y": pos[1],
                "moving": self._flight is not None,
                "pulse": pulse,
                "predictive_lock": dict(pred) if pred is not None else None,
                "anchor": self._anchor,
            }

    @property
    def visible(self) -> bool:
        return bool(self.snapshot()["visible"])


class CopilotAnnotationState:
    """Headless-safe annotation state store driving the transparent PySide6 overlay."""

    def __init__(self, *, default_ttl_s: float = 4.0, backdrop_max_age_s: float = 5.0) -> None:
        self.default_ttl_s = max(0.5, float(default_ttl_s))
        self.backdrop_max_age_s = max(0.5, float(backdrop_max_age_s))
        self._items: list[OverlayAnnotation] = []
        self._backdrop_image: Any = None
        self._backdrop_bounds: Optional[dict[str, int]] = None
        self._backdrop_captured_at: Optional[float] = None
        self.agent_cursor = AgentCursorState()
        self._action_trail: list[dict[str, Any]] = []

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

    def contrast_for_point(
        self,
        x: int = 0,
        y: int = 0,
        *,
        norm_x: Optional[float] = None,
        norm_y: Optional[float] = None,
        semantic_color: str = "#22c55e",
        now: Optional[float] = None,
    ) -> OverlayContrastStyle:
        """Public wrapper to sample opposing static white/black contrast at a screen point."""
        return self._style_for(
            int(x),
            int(y),
            norm_x=norm_x,
            norm_y=norm_y,
            semantic_color=semantic_color,
            now=now,
        )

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
        aid = str(item.annotation_id or "").strip()
        if aid:
            self._items = [it for it in self._items if it.annotation_id != aid]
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
                annotation_id=aid,
                step_num=int(item.step_num or 0),
                stroke_color=str(item.stroke_color or item.color),
            )
        )

    def remove(self, annotation_id: str) -> int:
        aid = str(annotation_id or "").strip()
        if not aid:
            return 0
        before = len(self._items)
        self._items = [it for it in self._items if it.annotation_id != aid]
        return before - len(self._items)

    @staticmethod
    def _freestanding_stroke_for(semantic_color: str, contrast_mode: str, plate_border: str) -> str:
        """Pick high-contrast ink for shapes drawn directly over the screen backdrop (opposite of plate bg)."""
        sem = normalize_semantic_color(semantic_color or "#f97316", default="#f97316")
        if contrast_mode == "dark_plate":
            # Light screen backdrop -> deeper semantic shade (>= 3:1 against white screen)
            deep = _LIGHT_PLATE_SEMANTIC_BORDER.get(sem, sem)
            return deep if wcag_contrast_ratio(deep, _LIGHT_PLATE_BG) >= 3.0 else "#334155"
        # Dark or busy/ambiguous screen backdrop -> vivid luminous semantic ink (>= 3:1 against dark screen)
        return sem if wcag_contrast_ratio(sem, _DARK_PLATE_BG) >= 3.0 else plate_border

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
        stroke = self._freestanding_stroke_for(semantic_color, style.mode, style.border_color)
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
            stroke_color=stroke,
        )
        self.add(ann)
        return ann

    def show_annotation(
        self,
        kind: str,
        x: int,
        y: int,
        *,
        w: int = 0,
        h: int = 0,
        x2: int = 0,
        y2: int = 0,
        label: str = "",
        norm_x: Optional[float] = None,
        norm_y: Optional[float] = None,
        semantic_color: str = "#22d3ee",
        ttl_s: float = 10.0,
        annotation_id: str = "",
        step_num: int = 0,
        now: Optional[float] = None,
    ) -> OverlayAnnotation:
        """Show a box, highlight, circle, arrow, step badge, card, point, or plated text label on the overlay."""
        k = (kind or "label").strip().lower()
        if k in ("text", "label"):
            k = "text_reply"
        elif k in ("callout", "answer"):
            k = "card"
        elif k in ("rect", "rectangle"):
            k = "box"
        elif k == "badge":
            k = "step"
        style = self._style_for(int(x), int(y), norm_x=norm_x, norm_y=norm_y, semantic_color=semantic_color, now=now)
        stroke = self._freestanding_stroke_for(semantic_color, style.mode, style.border_color)
        ann = OverlayAnnotation(
            kind=k,
            x=int(x),
            y=int(y),
            w=int(w),
            h=int(h),
            x2=int(x2),
            y2=int(y2),
            label=str(label or ""),
            color=style.border_color,
            expires_at=(time.monotonic() if now is None else now) + max(0.5, ttl_s),
            bg_color=style.plate_bg,
            bg_alpha=style.plate_alpha,
            text_color=style.text_color,
            contrast_mode=style.mode,
            annotation_id=str(annotation_id or "").strip(),
            step_num=max(1, int(step_num)) if k == "step" else 0,
            stroke_color=stroke,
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

    def record_action_step(
        self,
        label: str,
        *,
        via: str = "",
        ms: Optional[float] = None,
        ttl_s: float = 4.5,
        now: Optional[float] = None,
    ) -> None:
        """Record a compact verified step for the live overlay action timeline (max 3 recent steps)."""
        ts = time.monotonic() if now is None else float(now)
        clean = " ".join(str(label or "").split())[:40]
        if not clean:
            return
        self._action_trail = [s for s in self._action_trail if float(s.get("expires_at") or 0.0) > ts]
        self._action_trail.append(
            {
                "label": clean,
                "via": str(via or "").strip(),
                "ms": round(float(ms), 1) if ms is not None else None,
                "expires_at": ts + max(0.5, float(ttl_s)),
            }
        )
        if len(self._action_trail) > 3:
            self._action_trail = self._action_trail[-3:]

    def recent_action_steps(self, *, limit: int = 3, now: Optional[float] = None) -> list[dict[str, Any]]:
        ts = time.monotonic() if now is None else float(now)
        self._action_trail = [s for s in self._action_trail if float(s.get("expires_at") or 0.0) > ts]
        return [dict(s) for s in self._action_trail[-max(1, int(limit)) :]]

    def clear(self, *, clear_backdrop: bool = True) -> None:
        self._items.clear()
        self._action_trail.clear()
        self.agent_cursor.clear_predictive_lock()
        if clear_backdrop:
            self._backdrop_image = None
            self._backdrop_bounds = None
            self._backdrop_captured_at = None


def create_qt_copilot_overlay(
    state: CopilotAnnotationState,
    *,
    display_bounds: Optional[Mapping[str, int]] = None,
):
    """Create a transparent click-through PySide6 overlay bound to ``display_bounds`` (or primary screen)."""
    from PySide6.QtCore import QRect, QRectF, Qt, QTimer
    from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPen
    from PySide6.QtWidgets import QApplication, QWidget

    if QApplication.instance() is None:
        return None

    class _CopilotOverlayWidget(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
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
            self._pinned_for_cursor = False
            self._timer = QTimer(self)
            self._timer.setInterval(16)
            self._timer.timeout.connect(self._on_tick)
            self._timer.start()
            _pin_macos_overlay_window(self)

        def ensure_pinned(self) -> bool:
            return _pin_macos_overlay_window(self)

        def showEvent(self, event) -> None:
            super().showEvent(event)
            _pin_macos_overlay_window(self)

        def _on_tick(self) -> None:
            cursor = state.agent_cursor.snapshot()
            visible = bool(cursor.get("visible"))
            if visible and not self._pinned_for_cursor:
                _pin_macos_overlay_window(self)
                self._pinned_for_cursor = True
            elif not visible and self._pinned_for_cursor:
                self._pinned_for_cursor = False
            self.update()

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
            overlay_font = QFont()
            overlay_font.setFamilies([".AppleSystemUIFont", "SF Pro Text", "Inter", "Quicksand", "Helvetica Neue"])
            overlay_font.setPointSize(OVERLAY_CARD_FONT_PT)
            overlay_font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(overlay_font)
            fm = painter.fontMetrics()
            max_w = max(1, self.width())
            max_h = max(1, self.height())
            ox, oy = self._origin_x, self._origin_y
            now_t = time.monotonic()
            pulse_wave = 0.5 + 0.5 * math.sin(now_t * 5.0)
            for it in items:
                lx = it.x - ox
                ly = it.y - oy
                lx2 = it.x2 - ox
                ly2 = it.y2 - oy
                # Skip annotations completely outside this monitor's overlay bounds
                min_x = min(lx, lx2 if it.kind == "arrow" else lx)
                max_x = max(lx + max(0, it.w), lx2 if it.kind == "arrow" else lx)
                min_y = min(ly, ly2 if it.kind == "arrow" else ly)
                max_y = max(ly + max(0, it.h), ly2 if it.kind == "arrow" else ly)
                if max_x < -160 or min_x > max_w + 160 or max_y < -160 or min_y > max_h + 160:
                    continue

                rem_s = max(0.0, it.expires_at - now_t)
                fade = min(1.0, rem_s / 0.85) if rem_s < 0.85 else 1.0
                painter.save()
                painter.setOpacity(max(0.05, fade))

                plate_border_color = QColor(it.color)
                shape_color = QColor(it.stroke_color or it.color)
                glow_color = QColor(shape_color)
                glow_color.setAlpha(int(75 + 75 * pulse_wave))
                pen = QPen(shape_color, 3.0)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                if it.kind in ("point", "target_preview"):
                    r = int((16 if it.kind == "target_preview" else 12) + 3 * pulse_wave)
                    painter.setPen(QPen(glow_color, 5.0))
                    painter.drawEllipse(lx - r, ly - r, r * 2, r * 2)
                    painter.setPen(pen)
                    painter.drawEllipse(lx - 12, ly - 12, 24, 24)
                    painter.drawEllipse(lx - 3, ly - 3, 6, 6)
                elif it.kind == "circle":
                    r = max(22, it.w // 2 if it.w > 0 else 32)
                    painter.setPen(QPen(glow_color, 6.0))
                    painter.drawEllipse(lx - r, ly - r, r * 2, r * 2)
                    painter.setPen(pen)
                    painter.drawEllipse(lx - r, ly - r, r * 2, r * 2)
                elif it.kind in ("highlight", "box"):
                    bw = max(28, it.w)
                    bh = max(24, it.h)
                    fill = QColor(shape_color)
                    fill.setAlpha(int(36 + 24 * pulse_wave))
                    painter.setPen(QPen(glow_color, 6.0))
                    painter.drawRoundedRect(lx, ly, bw, bh, 10, 10)
                    painter.setBrush(QBrush(fill))
                    painter.setPen(pen)
                    painter.drawRoundedRect(lx, ly, bw, bh, 10, 10)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                elif it.kind == "step":
                    r = 15
                    badge_fill = QColor(_LIGHT_PLATE_SEMANTIC_BORDER.get((it.stroke_color or it.color).lower(), "#c2410c"))
                    painter.setPen(QPen(glow_color, 6.0))
                    painter.drawEllipse(lx - r - 2, ly - r - 2, (r + 2) * 2, (r + 2) * 2)
                    painter.setBrush(QBrush(badge_fill))
                    painter.setPen(QPen(QColor("#ffffff"), 2.0))
                    painter.drawEllipse(lx - r, ly - r, r * 2, r * 2)
                    painter.setPen(QPen(QColor("#ffffff")))
                    painter.drawText(QRectF(lx - r, ly - r, r * 2, r * 2), Qt.AlignmentFlag.AlignCenter, str(max(1, it.step_num or 1)))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                elif it.kind == "arrow":
                    from PySide6.QtCore import QPointF
                    from PySide6.QtGui import QPainterPath, QPolygonF

                    dx = float(lx2 - lx)
                    dy = float(ly2 - ly)
                    dist = math.hypot(dx, dy)
                    if dist < 4.0:
                        lx = lx2 - 110 if lx2 >= 140 else lx2 + 110
                        ly = ly2 - 60 if ly2 >= 90 else ly2 + 60
                        dx, dy = float(lx2 - lx), float(ly2 - ly)
                        dist = math.hypot(dx, dy)
                    # Gentle animated bob along the arrow direction + curved arc
                    ux, uy = dx / dist, dy / dist
                    nx, ny = -uy, ux
                    bob = 5.0 * pulse_wave
                    sx, sy = lx + ux * bob, ly + uy * bob
                    ex, ey = float(lx2), float(ly2)
                    cx = (sx + ex) * 0.5 + nx * min(38.0, dist * 0.16)
                    cy = (sy + ey) * 0.5 + ny * min(38.0, dist * 0.16)
                    path = QPainterPath(QPointF(sx, sy))
                    path.quadTo(QPointF(cx, cy), QPointF(ex, ey))
                    painter.setPen(QPen(glow_color, 7.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    painter.drawPath(path)
                    painter.setPen(QPen(shape_color, 3.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    painter.drawPath(path)
                    # Crisp filled arrowhead aligned with curve tangent at tip
                    tx, ty = ex - cx, ey - cy
                    td = max(1.0, math.hypot(tx, ty))
                    tx, ty = tx / td, ty / td
                    ah_len, ah_w = 15.0, 8.0
                    p_left = QPointF(ex - tx * ah_len - ty * ah_w, ey - ty * ah_len + tx * ah_w)
                    p_right = QPointF(ex - tx * ah_len + ty * ah_w, ey - ty * ah_len - tx * ah_w)
                    painter.setBrush(QBrush(shape_color))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawPolygon(QPolygonF([QPointF(ex, ey), p_left, p_right]))
                    painter.setBrush(Qt.BrushStyle.NoBrush)

                if it.kind == "card" and it.label:
                    card_max_w = min(480, max_w - 24)
                    bound = fm.boundingRect(0, 0, card_max_w - 36, 700, int(Qt.TextFlag.TextWordWrap), it.label)
                    plate_w = min(card_max_w, max(200, bound.width() + 36))
                    plate_h = max(56, bound.height() + 28)
                    px = max(10, min(lx, max_w - plate_w - 10))
                    py = max(10, min(ly, max_h - plate_h - 10))
                    plate = QRectF(px, py, plate_w, plate_h)
                    bg = QColor(it.bg_color)
                    bg.setAlpha(max(245, min(255, int(it.bg_alpha))))
                    painter.setPen(QPen(glow_color, 5.0))
                    painter.drawRoundedRect(plate, 14.0, 14.0)
                    painter.setBrush(QBrush(bg))
                    painter.setPen(QPen(plate_border_color, 2.4))
                    painter.drawRoundedRect(plate, 14.0, 14.0)
                    painter.setPen(QPen(QColor(it.text_color)))
                    painter.drawText(
                        QRectF(px + 18, py + 14, plate_w - 36, plate_h - 28),
                        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
                        it.label,
                    )
                elif it.label:
                    text_rect = fm.boundingRect(it.label)
                    pad_x, pad_y = 14, 9
                    plate_w = min(max_w - 16, text_rect.width() + pad_x * 2)
                    plate_h = text_rect.height() + pad_y * 2
                    if it.kind == "arrow":
                        # Anchor callout pill cleanly behind the arrow tail so it never covers the shaft
                        px = (lx - plate_w - 8) if lx <= lx2 else (lx + 10)
                        py = (ly - plate_h - 4) if ly <= ly2 else (ly + 6)
                    elif it.kind in ("highlight", "box"):
                        px = lx
                        py = (ly - plate_h - 6) if ly >= plate_h + 14 else (ly + max(24, it.h) + 6)
                    elif it.kind == "step":
                        px = lx + 22
                        py = ly - plate_h // 2
                    else:
                        px = lx + (20 if it.kind != "text_reply" else 0)
                        py = ly - (plate_h // 2 if it.kind != "text_reply" else 0)
                    # Clamp strictly inside selected display viewport so text/plate never clips at edges
                    px = max(8, min(px, max_w - plate_w - 8))
                    py = max(8, min(py, max_h - plate_h - 8))
                    plate = QRectF(px, py, plate_w, plate_h)
                    bg = QColor(it.bg_color)
                    bg.setAlpha(max(245, min(255, int(it.bg_alpha))))
                    painter.setBrush(QBrush(bg))
                    painter.setPen(QPen(plate_border_color, 2.2))
                    painter.drawRoundedRect(plate, 10.0, 10.0)
                    painter.setPen(QPen(QColor(it.text_color)))
                    painter.drawText(plate, Qt.AlignmentFlag.AlignCenter, it.label)
                painter.restore()
            painter.end()

        def _paint_agent_cursor(self, painter, cursor) -> None:
            from PySide6.QtCore import QPointF
            from PySide6.QtGui import QPainterPath, QPolygonF, QRadialGradient

            cx = float(cursor["x"]) - self._origin_x
            cy = float(cursor["y"]) - self._origin_y
            margin = 60.0
            if cx < -margin or cy < -margin or cx > self.width() + margin or cy > self.height() + margin:
                return
            opacity = float(cursor.get("opacity", 1.0))
            if opacity <= 0.01:
                return
            painter.save()
            painter.setOpacity(max(0.0, min(1.0, opacity)))
            accent = QColor(AGENT_CURSOR_RING_COLOR)

            pulse = cursor.get("pulse")
            if pulse is not None:
                frac, kind = pulse
                radius = 12.0 + 32.0 * frac
                ring = QColor("#22c55e" if kind != "right_click" else "#a855f7")
                ring.setAlpha(int(235 * (1.0 - frac)))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(ring, 3.0))
                painter.drawEllipse(QPointF(cx, cy), radius, radius)
                if kind == "double_click":
                    painter.drawEllipse(QPointF(cx, cy), radius * 0.6, radius * 0.6)

            # Luminous green halo + crisp green ring (OpenAI Computer Use style)
            glow = QRadialGradient(QPointF(cx, cy), 28.0)
            g0 = QColor(accent)
            g0.setAlpha(95)
            g1 = QColor(accent)
            g1.setAlpha(0)
            glow.setColorAt(0.0, g0)
            glow.setColorAt(1.0, g1)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(glow))
            painter.drawEllipse(QPointF(cx, cy), 28.0, 28.0)
            ring = QColor(accent)
            ring.setAlpha(235)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ring, 2.4))
            painter.drawEllipse(QPointF(cx, cy), 16.0, 16.0)

            # OpenAI Computer Use sleek dark-filled pointer with crisp white border + soft shadow
            pts = [
                (0.0, 0.0),
                (0.0, 22.5),
                (5.4, 17.4),
                (9.2, 25.2),
                (12.6, 23.6),
                (8.8, 15.8),
                (16.4, 15.6),
            ]
            shadow_poly = QPolygonF([QPointF(cx + px + 1.4, cy + py + 2.0) for px, py in pts])
            shadow_path = QPainterPath()
            shadow_path.addPolygon(shadow_poly)
            shadow_path.closeSubpath()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(0, 0, 0, 90)))
            painter.drawPath(shadow_path)

            poly = QPolygonF([QPointF(cx + px, cy + py) for px, py in pts])
            path = QPainterPath()
            path.addPolygon(poly)
            path.closeSubpath()
            cursor_pen = QPen(QColor(AGENT_CURSOR_STROKE_COLOR), 2.2)
            cursor_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            cursor_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(cursor_pen)
            painter.setBrush(QBrush(QColor(AGENT_CURSOR_FILL_COLOR)))
            painter.drawPath(path)
            painter.restore()

    return _CopilotOverlayWidget()



# ---------------------------------------------------------------------------
# Decisions Live caption pill: shows streamed model reply text (transcript_model)
# near the bottom-centre of the primary screen, then fades away.
# ---------------------------------------------------------------------------

def _pin_macos_overlay_window(widget) -> bool:
    """Pin a Qt overlay's native macOS NSWindow/NSPanel above all apps and across Spaces.

    Same AppKit bridge as the hidden voice indicator: on macOS ``Qt.WindowType.Tool``
    creates an NSPanel whose ``hidesOnDeactivate`` defaults to True, so macOS hides it
    whenever another app (e.g. Brave) is active or a full-screen Space is shown.
    Returns True when the native window was configured; safe no-op off macOS/cocoa
    (other platforms, headless/offscreen Qt tests) or if the native handle is missing.
    """
    import platform as _platform

    if _platform.system() != "Darwin":
        return False
    try:
        from PySide6.QtGui import QGuiApplication

        if QGuiApplication.platformName() != "cocoa":
            return False
        import objc
        from AppKit import (
            NSStatusWindowLevel,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowCollectionBehaviorFullScreenAuxiliary,
            NSWindowCollectionBehaviorIgnoresCycle,
            NSWindowCollectionBehaviorStationary,
        )

        # NSWindowStyleMaskNonactivatingPanel (1 << 7) guarantees macOS never activates
        # Decisions or steals key focus from the user's active app (e.g. Brave) when
        # the caption pill or cursor overlay is shown or ordered front.
        nonactivating_mask = 1 << 7

        native_view = objc.objc_object(c_void_p=int(widget.winId()))
        native_window = native_view.window()
        if native_window is None:
            return False
        if hasattr(native_window, "styleMask") and hasattr(native_window, "setStyleMask_"):
            try:
                cur_mask = int(native_window.styleMask())
                if not (cur_mask & nonactivating_mask):
                    native_window.setStyleMask_(cur_mask | nonactivating_mask)
            except Exception:
                pass
        if hasattr(native_window, "setBecomesKeyOnlyIfNeeded_"):
            try:
                native_window.setBecomesKeyOnlyIfNeeded_(True)
            except Exception:
                pass
        native_window.setHidesOnDeactivate_(False)
        native_window.setLevel_(NSStatusWindowLevel)
        native_window.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
            | NSWindowCollectionBehaviorStationary
            | NSWindowCollectionBehaviorIgnoresCycle
        )
        native_window.setIgnoresMouseEvents_(True)
        if widget.isVisible() and hasattr(native_window, "orderFrontRegardless"):
            try:
                native_window.orderFrontRegardless()
            except Exception:
                pass
        return True
    except Exception:
        return False


LIVE_CAPTION_MAX_WIDTH = 820
LIVE_CAPTION_CARD_MAX_WIDTH = 500
LIVE_CAPTION_MAX_LINES = 2
LIVE_CAPTION_MAX_BULLETS = 4
LIVE_CAPTION_LINGER_MS = 2600
LIVE_CAPTION_CARD_LINGER_MS = 4800
LIVE_CAPTION_FADE_MS = 450
LIVE_CAPTION_BOTTOM_MARGIN = 72


def join_live_caption_text(buffer: str) -> str:
    """Collapse streamed chunk whitespace so words never run together or double-space."""
    return " ".join(str(buffer or "").split())


def format_live_caption_points(
    text: str,
    *,
    has_anchor: bool = False,
    max_bullets: int = LIVE_CAPTION_MAX_BULLETS,
) -> tuple[str, list[str]]:
    """Parse structured bullet/numbered points or multi-point explanations into `(title, bullets)`.

    Returns `("", [])` for short conversational or status lines so they render in the
    standard compact bottom-centre pill.
    """
    raw = str(text or "").replace("\u2014", " - ").replace("\u2013", " - ").strip()
    if not raw:
        return "", []

    bullet_re = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+(.+)$")
    raw_lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]

    # 1) Explicit multiline bullets or numbered items
    explicit_bullets: list[str] = []
    title = ""
    for i, ln in enumerate(raw_lines):
        m = bullet_re.match(ln)
        if m:
            item = " ".join(m.group(1).split()).strip()
            if item:
                explicit_bullets.append(item)
        elif i == 0 and not explicit_bullets:
            title = " ".join(ln.split()).strip().rstrip(":")
    if len(explicit_bullets) >= 2:
        return title[:80], explicit_bullets[:max_bullets]

    # 2) Inline numbered or ordinal breakdown ("1. ... 2. ...", "First, ... Second, ...")
    flat = " ".join(raw.split())
    inline_num = re.split(r"(?:^|\s+)(?:\d+[.)]|[-*\u2022])\s+", flat)
    inline_num = [p.strip(" ;.") for p in inline_num if p.strip(" ;.")]
    if len(inline_num) >= 3 and re.search(r"(?:^|\s)(?:1[.)]|[-*\u2022])\s+", flat):
        lead = inline_num[0] if not re.match(r"^(?:1[.)]|[-*\u2022])\s+", flat) else ""
        pts = inline_num[1:] if lead else inline_num
        if len(pts) >= 2:
            return lead.rstrip(":")[:80], pts[:max_bullets]

    ord_re = re.compile(r"(?i)\b(?:first(?:ly)?|second(?:ly)?|third(?:ly)?|fourth(?:ly)?|finally|also|next)\s*[,:]\s+")
    if len(ord_re.findall(flat)) >= 2:
        parts = [p.strip(" ;.") for p in ord_re.split(flat) if p.strip(" ;.")]
        if len(parts) >= 2:
            lead = ""
            if len(parts) >= 3 and len(parts[0]) <= 68 and parts[0].endswith((":", "points", "issues", "options")):
                lead = parts[0].rstrip(":")
                parts = parts[1:]
            return lead[:80], parts[:max_bullets]

    # 3) Long anchored multi-sentence screen breakdown -> consolidate into crisp scannable points
    if has_anchor and len(flat) >= 115:
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", flat) if len(s.strip()) >= 12]
        if len(sents) >= 2:
            if len(sents) >= 3 and len(sents[0]) <= 64 and ":" in sents[0]:
                return sents[0].rstrip(":")[:80], sents[1 : 1 + max_bullets]
            return "", sents[:max_bullets]

    return "", []


def compute_anchored_caption_rect(
    anchor_rect: tuple[int, int, int, int],
    card_size: tuple[int, int],
    screen_rect: tuple[int, int, int, int],
    *,
    gap: int = 14,
    margin: int = 16,
) -> tuple[int, int, str]:
    """Place a caption card beside `anchor_rect` (right -> left -> below -> above), clamped to `screen_rect`.

    Returns `(x, y, side)` where `side` is `'right' | 'left' | 'below' | 'above'`.
    """
    ax, ay, aw, ah = anchor_rect
    cw, ch = card_size
    sx, sy, sw, sh = screen_rect
    min_x, max_x = sx + margin, max(sx + margin, sx + sw - cw - margin)
    min_y, max_y = sy + margin, max(sy + margin, sy + sh - ch - margin)

    # Prefer right of target
    if ax + aw + gap + cw <= sx + sw - margin:
        x = ax + aw + gap
        y = max(min_y, min(max_y, ay))
        return int(x), int(y), "right"
    # Flip to left of target
    if ax - gap - cw >= sx + margin:
        x = ax - gap - cw
        y = max(min_y, min(max_y, ay))
        return int(x), int(y), "left"
    # Below target
    if ay + ah + gap + ch <= sy + sh - margin:
        x = max(min_x, min(max_x, ax))
        y = ay + ah + gap
        return int(x), int(y), "below"
    # Above target (clamped)
    x = max(min_x, min(max_x, ax))
    y = max(min_y, min(max_y, ay - gap - ch))
    return int(x), int(y), "above"


def create_qt_live_caption(max_width: int = LIVE_CAPTION_MAX_WIDTH):
    """Create the click-through, non-activating Live caption pill (call on the Qt main thread)."""
    from PySide6.QtCore import QRect, QRectF, Qt, QTimer, QPropertyAnimation, QEasingCurve
    from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QBrush
    from PySide6.QtWidgets import QApplication, QWidget

    if QApplication.instance() is None:
        return None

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
            # Create the native window now and pin it before it is ever shown.
            self.winId()
            _pin_macos_overlay_window(self)
            self._text = ""
            self._lines: list[str] = []
            self._card_title: str = ""
            self._card_bullets: list[str] = []
            self._anchor_rect: Optional[tuple[int, int, int, int]] = None
            self._anchor_side: str = ""
            self._contrast_style: Optional[OverlayContrastStyle] = None
            self._max_width = int(max_width)
            self._font = QFont()
            self._font.setFamilies([".AppleSystemUIFont", "SF Pro Text", "Inter", "Helvetica Neue"])
            self._font.setPointSize(LIVE_CAPTION_FONT_PT)
            self._font.setWeight(QFont.Weight.DemiBold)
            self._card_title_font = QFont(self._font)
            self._card_title_font.setPointSize(LIVE_CAPTION_CARD_TITLE_PT)
            self._card_title_font.setWeight(QFont.Weight.Bold)
            self._card_body_font = QFont(self._font)
            self._card_body_font.setPointSize(LIVE_CAPTION_CARD_BODY_PT)
            self._card_body_font.setWeight(QFont.Weight.Medium)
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

        def showEvent(self, event) -> None:
            super().showEvent(event)
            _pin_macos_overlay_window(self)

        # -- public (main thread only) --
        def text(self) -> str:
            return self._text

        def lines(self) -> list[str]:
            return list(self._lines)

        def show_caption(
            self,
            text: str,
            *,
            anchor_rect: Optional[tuple[int, int, int, int]] = None,
            contrast_style: Optional[OverlayContrastStyle] = None,
        ) -> None:
            raw_clean = str(text or "").strip()
            if not raw_clean:
                return
            title, bullets = format_live_caption_points(raw_clean, has_anchor=(anchor_rect is not None))
            flat = join_live_caption_text(raw_clean)
            if not flat and not bullets:
                return
            self._fade.stop()
            self.setWindowOpacity(1.0)
            self._text = flat
            self._card_title = title
            self._card_bullets = list(bullets)
            self._anchor_rect = tuple(int(v) for v in anchor_rect) if (anchor_rect and len(anchor_rect) == 4) else None
            self._contrast_style = contrast_style
            self._relayout()
            if not self.isVisible():
                self.show()
            # Never call self.raise_() here: on macOS Cocoa raise_() can activate the
            # panel and steal key focus from the user's browser/editor. _pin_macos_overlay_window
            # orders the non-activating panel front via orderFrontRegardless().
            _pin_macos_overlay_window(self)
            self.update()
            self._linger.setInterval(LIVE_CAPTION_CARD_LINGER_MS if self._card_bullets else LIVE_CAPTION_LINGER_MS)
            self._linger.start()

        def hide_caption(self) -> None:
            self._linger.stop()
            self._fade.stop()
            self._text = ""
            self._lines = []
            self._card_title = ""
            self._card_bullets = []
            self._anchor_rect = None
            self._anchor_side = ""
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

        def _wrap(self, text: str, width: int, font: Optional[QFont] = None) -> list[str]:
            fm = QFontMetrics(font or self._font)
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

        def _screen_geo_for_anchor(self) -> QRect:
            if self._anchor_rect is not None:
                ax, ay, aw, ah = self._anchor_rect
                cx, cy = ax + aw // 2, ay + ah // 2
                for scr in QApplication.screens():
                    g = scr.availableGeometry()
                    if g.contains(cx, cy):
                        return g
            screen = QApplication.primaryScreen()
            return screen.availableGeometry() if screen is not None else QRect(0, 0, 1440, 900)

        def _relayout(self) -> None:
            geo = self._screen_geo_for_anchor()
            if self._card_bullets:
                pad_x, pad_y = 16, 14
                bullet_indent = 14
                max_w = min(LIVE_CAPTION_CARD_MAX_WIDTH, max(220, geo.width() - 32))
                text_w = max_w - pad_x * 2
                fm_title = QFontMetrics(self._card_title_font)
                fm_body = QFontMetrics(self._card_body_font)
                rendered_lines: list[str] = []
                total_h = pad_y * 2
                widest = 0
                if self._card_title:
                    t_lines = self._wrap(self._card_title, text_w, self._card_title_font)[:2]
                    for tl in t_lines:
                        rendered_lines.append(f"__TITLE__:{tl}")
                        widest = max(widest, fm_title.horizontalAdvance(tl))
                    total_h += len(t_lines) * fm_title.height() + 6
                for idx_b, btxt in enumerate(self._card_bullets):
                    b_lines = self._wrap(btxt, text_w - bullet_indent, self._card_body_font)[:2]
                    for j, bl in enumerate(b_lines):
                        prefix = "\u2022 " if j == 0 else "  "
                        rendered_lines.append(f"__BULLET__:{prefix}{bl}")
                        widest = max(widest, fm_body.horizontalAdvance(prefix + bl) + 4)
                    total_h += len(b_lines) * fm_body.height() + (4 if idx_b < len(self._card_bullets) - 1 else 0)
                self._lines = rendered_lines
                w = min(max_w, max(220, widest + pad_x * 2))
                h = max(44, total_h)
                if self._anchor_rect is not None:
                    x, y, side = compute_anchored_caption_rect(
                        self._anchor_rect,
                        (int(w), int(h)),
                        (geo.x(), geo.y(), geo.width(), geo.height()),
                    )
                    self._anchor_side = side
                else:
                    self._anchor_side = ""
                    x = geo.x() + (geo.width() - w) // 2
                    y = geo.y() + geo.height() - h - LIVE_CAPTION_BOTTOM_MARGIN
                self.setGeometry(QRect(int(x), int(y), int(w), int(h)))
                return

            self._anchor_side = ""
            fm = QFontMetrics(self._font)
            pad_x, pad_y = 28, 16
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
            rect = QRectF(self.rect()).adjusted(1.5, 1.0, -1.5, -2.0)
            is_card = bool(self._card_bullets)
            radius = 12.0 if is_card else min(rect.height() / 2.0, 20.0)
            painter.setPen(Qt.PenStyle.NoPen)
            for i, alpha in enumerate((10, 16, 24)):
                spread = 1.5 - i * 0.5
                shadow_rect = rect.adjusted(-spread, -spread + 1.0, spread, spread + 1.0)
                painter.setBrush(QBrush(QColor(0, 0, 0, alpha)))
                painter.drawRoundedRect(shadow_rect, radius + spread, radius + spread)
            is_light_plate = bool(
                self._contrast_style is not None and self._contrast_style.mode == "light_plate"
            )
            bg_hex = (
                self._contrast_style.plate_bg
                if self._contrast_style is not None
                else _DARK_PLATE_BG
            )
            fg_hex = (
                self._contrast_style.text_color
                if self._contrast_style is not None
                else _DARK_PLATE_TEXT
            )
            bg = QColor(bg_hex)
            bg.setAlpha(252)
            border_color = QColor(15, 23, 42, 68) if is_light_plate else QColor(255, 255, 255, 64)
            painter.setBrush(QBrush(bg))
            painter.setPen(QPen(border_color, 1.6))
            painter.drawRoundedRect(rect, radius, radius)

            if is_card:
                # Subtle target-facing accent bar when anchored beside a screen element
                if self._anchor_side in ("right", "left"):
                    bar_x = rect.left() + 4.0 if self._anchor_side == "right" else rect.right() - 6.0
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(QColor(AGENT_CURSOR_RING_COLOR)))
                    painter.drawRoundedRect(QRectF(bar_x, rect.top() + 12.0, 3.0, max(16.0, rect.height() - 24.0)), 1.5, 1.5)
                fm_title = QFontMetrics(self._card_title_font)
                fm_body = QFontMetrics(self._card_body_font)
                y_cur = rect.top() + 14.0
                pad_x = 18.0
                title_done = False
                for raw_ln in self._lines:
                    if raw_ln.startswith("__TITLE__:"):
                        txt = raw_ln[len("__TITLE__:"):]
                        painter.setFont(self._card_title_font)
                        painter.setPen(QPen(QColor(fg_hex)))
                        painter.drawText(
                            QRectF(rect.left() + pad_x, y_cur, rect.width() - pad_x * 2, fm_title.height()),
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                            txt,
                        )
                        y_cur += fm_title.height()
                        title_done = True
                    else:
                        if title_done:
                            y_cur += 6.0
                            title_done = False
                        txt = raw_ln[len("__BULLET__:"):] if raw_ln.startswith("__BULLET__:") else raw_ln
                        painter.setFont(self._card_body_font)
                        painter.setPen(QPen(QColor(fg_hex)))
                        painter.drawText(
                            QRectF(rect.left() + pad_x, y_cur, rect.width() - pad_x * 2, fm_body.height()),
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                            txt,
                        )
                        y_cur += fm_body.height() + 2.0
                painter.end()
                return

            painter.setFont(self._font)
            painter.setPen(QPen(QColor(fg_hex)))
            fm = QFontMetrics(self._font)
            pad_y = 16
            for i, ln in enumerate(self._lines):
                line_rect = QRectF(rect.left(), rect.top() + pad_y - 1 + i * fm.height(), rect.width(), fm.height())
                painter.drawText(line_rect, Qt.AlignmentFlag.AlignCenter, ln)
            painter.end()

    return _LiveCaptionPill()
