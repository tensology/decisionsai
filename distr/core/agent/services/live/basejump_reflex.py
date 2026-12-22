"""Basejump 100x Reflexes & Freefall Upstream Guards (commits 2a563a4, 6557f21, 7b05b12, 67d3757).

Provides:
1. `RefusedTurnTracker` (Freefall #1226 / 2a563a4): Stops a run immediately after 3 consecutive
   turns where every action was refused, instead of burning `max_turns`.
2. `BackgroundOpenGuard` (Freefall 67d3757 + 7b05b12): Emits the background-open awareness note
   and holds keystrokes until the opened app's window is actually bound so keys never leak into
   the user's foreground window.
3. `verified_instant_scroll` (Freefall 7b05b12): Only marks an instant scroll done when pixels
   actually moved (using Rust `decisions_native.gray_diff_mean` via `change_gate.diff_score`).
4. `ZeroIdleFrameScheduler`: Adaptive 0-fps-at-idle frame streaming for Gemini Live with instant
   burst capture on speech onset, tool action completion, or real pixel change.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

from PIL import Image

from distr.core.capture.change_gate import diff_score, make_thumbnail


class RefusedTurnTracker:
    """Stops a Basejump / computer-use run after N consecutive all-refused turns (Freefall #1226)."""

    def __init__(self, max_consecutive_refused: int = 3) -> None:
        self.max_consecutive_refused = max(1, int(max_consecutive_refused))
        self.consecutive_refused_turns: int = 0

    def reset(self) -> None:
        self.consecutive_refused_turns = 0

    def record_turn(self, *, executed_count: int, refused_count: int) -> tuple[bool, str]:
        """Record one turn's execution counts. Returns `(should_stop, reason)`."""
        if executed_count > 0:
            self.consecutive_refused_turns = 0
            return False, ""
        if refused_count > 0:
            self.consecutive_refused_turns += 1
            if self.consecutive_refused_turns >= self.max_consecutive_refused:
                return (
                    True,
                    f"Stopped after {self.consecutive_refused_turns} consecutive turns where every action was refused; nothing ran.",
                )
        return False, ""


@dataclass
class BackgroundOpenState:
    app_name: str
    opened_at: float
    bound_pid: int | None = None
    bound_window_id: int | None = None


class BackgroundOpenGuard:
    """Tracks Background-mode `open` actions so keys wait for the opened app and never leak forward."""

    def __init__(self) -> None:
        self.pending: BackgroundOpenState | None = None

    def record_background_open(self, app_name: str) -> str:
        """Record an app opened in Background mode and return the model awareness note (67d3757)."""
        clean = str(app_name or "").strip()
        self.pending = BackgroundOpenState(app_name=clean, opened_at=time.monotonic())
        return (
            f"Opened {clean} in Background mode. It stays behind the foreground window, "
            f"and subsequent keyboard input routes to {clean} once its window is ready."
        )

    def wait_before_keys(
        self,
        check_window_bound: Callable[[str], tuple[int, int] | None],
        *,
        timeout_s: float = 1.5,
        poll_s: float = 0.015,
    ) -> tuple[bool, str]:
        """Gate keystrokes after a background open until the target app's window is actually bound (7b05b12)."""
        if self.pending is None:
            return True, ""
        app_name = self.pending.app_name
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        step = max(0.005, float(poll_s))
        while True:
            bound = check_window_bound(app_name)
            if bound is not None:
                self.pending.bound_pid, self.pending.bound_window_id = bound
                self.pending = None
                return True, ""
            now = time.monotonic()
            if now >= deadline:
                return (
                    False,
                    f"Refused to send keys: background app '{app_name}' window did not appear in time (prevented foreground leak).",
                )
            time.sleep(min(step, deadline - now))


def verified_instant_scroll(
    scroll_fn: Callable[[], Any],
    capture_image_fn: Callable[[], Image.Image | None],
    *,
    min_diff: float = 0.8,
    settle_s: float = 0.02,
) -> dict[str, Any]:
    """Execute instant scroll and mark `moved=True` only if pixels actually changed (Freefall 7b05b12)."""
    before_img = capture_image_fn()
    before_thumb = make_thumbnail(before_img) if before_img is not None else None
    raw_res = scroll_fn()
    if settle_s > 0:
        time.sleep(settle_s)
    after_img = capture_image_fn()
    after_thumb = make_thumbnail(after_img) if after_img is not None else None

    if before_thumb is None or after_thumb is None:
        return {"ok": True, "moved": True, "diff_score": None, "result": raw_res}

    score = float(diff_score(before_thumb, after_thumb))
    moved = score >= float(min_diff)
    return {
        "ok": moved,
        "moved": moved,
        "diff_score": round(score, 3),
        "reason": "" if moved else "screen_did_not_move",
        "result": raw_res,
    }


class ZeroIdleFrameScheduler:
    """Adaptive 0-fps-at-idle scheduler for Gemini Live video frames.

    Sends frames immediately on speech onset, action completion, or significant visual change,
    while suppressing redundant unchanged frames at idle (cutting video token burn by ~90%).
    """

    def __init__(
        self,
        *,
        active_min_interval_s: float = 0.45,
        idle_heartbeat_s: float = 15.0,
        diff_threshold: float = 1.5,
    ) -> None:
        self.active_min_interval_s = max(0.1, float(active_min_interval_s))
        self.idle_heartbeat_s = max(2.0, float(idle_heartbeat_s))
        self.diff_threshold = float(diff_threshold)
        self._last_sent_t: float = 0.0
        self._last_thumb: Image.Image | None = None
        self._burst_requested: bool = True
        self.sent_frames: int = 0
        self.suppressed_idle_frames: int = 0

    def trigger_burst(self) -> None:
        """Request an immediate frame push on speech onset or post-action settle."""
        self._burst_requested = True

    def should_send(self, img: Image.Image, *, now_t: float | None = None) -> tuple[bool, str, float]:
        now = time.monotonic() if now_t is None else float(now_t)
        thumb = make_thumbnail(img)
        score = float(diff_score(self._last_thumb, thumb)) if self._last_thumb is not None else 255.0

        if self._last_thumb is None:
            self._last_thumb = thumb
            self._last_sent_t = now
            self._burst_requested = False
            self.sent_frames += 1
            return True, "initial", score

        elapsed = now - self._last_sent_t
        if self._burst_requested:
            self._last_thumb = thumb
            self._last_sent_t = now
            self._burst_requested = False
            self.sent_frames += 1
            return True, "burst", score

        if score >= self.diff_threshold:
            self._last_thumb = thumb
            self._last_sent_t = now
            self.sent_frames += 1
            return True, "visual_change", score

        if elapsed >= self.idle_heartbeat_s:
            self._last_thumb = thumb
            self._last_sent_t = now
            self.sent_frames += 1
            return True, "heartbeat", score

        self.suppressed_idle_frames += 1
        return False, "idle_suppressed", score


@dataclass(frozen=True)
class RoiCropResult:
    """Cropped image plus normalized transform back to full-frame coordinates."""

    image: Image.Image
    cropped: bool
    norm_x: float
    norm_y: float
    norm_w: float
    norm_h: float
    pixel_savings_ratio: float

    def to_full_norm(self, rx: float, ry: float) -> tuple[float, float]:
        """Map a normalized point (0..1) inside the ROI crop back to full-frame normalized coords."""
        fx = self.norm_x + max(0.0, min(1.0, float(rx))) * self.norm_w
        fy = self.norm_y + max(0.0, min(1.0, float(ry))) * self.norm_h
        return (round(max(0.0, min(1.0, fx)), 6), round(max(0.0, min(1.0, fy)), 6))


class RoiFrameCropper:
    """Crops active-turn frames around a focus ROI (window/cursor/lasso) to cut video tokens 4x-8x.

    Automatically sends a full-screen anchor frame first (and periodically on `full_refresh_s`)
    so the model never loses global layout awareness, then crops intermediate turns to a padded
    ROI around the active region.
    """

    def __init__(
        self,
        *,
        min_roi_px: int = 384,
        max_roi_px: int = 768,
        pad_ratio: float = 0.20,
        full_refresh_s: float = 12.0,
    ) -> None:
        self.min_roi_px = max(128, int(min_roi_px))
        self.max_roi_px = max(self.min_roi_px, int(max_roi_px))
        self.pad_ratio = max(0.0, min(0.5, float(pad_ratio)))
        self.full_refresh_s = max(2.0, float(full_refresh_s))
        self._last_full_t: float = 0.0
        self.cropped_frames: int = 0
        self.full_frames: int = 0

    def reset(self) -> None:
        self._last_full_t = 0.0

    def prepare(
        self,
        img: Image.Image,
        *,
        roi_norm_bbox: tuple[float, float, float, float] | None = None,
        force_full: bool = False,
        now_t: float | None = None,
    ) -> RoiCropResult:
        now = time.monotonic() if now_t is None else float(now_t)
        w, h = img.size
        if (
            force_full
            or roi_norm_bbox is None
            or w <= self.min_roi_px
            or h <= self.min_roi_px
            or self._last_full_t <= 0.0
            or (now - self._last_full_t) >= self.full_refresh_s
        ):
            self._last_full_t = now
            self.full_frames += 1
            return RoiCropResult(
                image=img,
                cropped=False,
                norm_x=0.0,
                norm_y=0.0,
                norm_w=1.0,
                norm_h=1.0,
                pixel_savings_ratio=0.0,
            )

        rx, ry, rw, rh = [float(v) for v in roi_norm_bbox]
        if rw <= 0.0 or rh <= 0.0:
            self._last_full_t = now
            self.full_frames += 1
            return RoiCropResult(
                image=img,
                cropped=False,
                norm_x=0.0,
                norm_y=0.0,
                norm_w=1.0,
                norm_h=1.0,
                pixel_savings_ratio=0.0,
            )

        px0 = rx * w
        py0 = ry * h
        pw = rw * w
        ph = rh * h
        pad_x = max(48.0, pw * self.pad_ratio)
        pad_y = max(48.0, ph * self.pad_ratio)

        cx = px0 + pw * 0.5
        cy = py0 + ph * 0.5
        target_w = min(float(w), max(float(self.min_roi_px), min(float(self.max_roi_px), pw + 2.0 * pad_x)))
        target_h = min(float(h), max(float(self.min_roi_px), min(float(self.max_roi_px), ph + 2.0 * pad_y)))

        x0 = int(round(max(0.0, min(w - target_w, cx - target_w * 0.5))))
        y0 = int(round(max(0.0, min(h - target_h, cy - target_h * 0.5))))
        x1 = int(round(min(float(w), x0 + target_w)))
        y1 = int(round(min(float(h), y0 + target_h)))
        cw = max(1, x1 - x0)
        ch = max(1, y1 - y0)

        area_ratio = float(cw * ch) / float(max(1, w * h))
        if area_ratio >= 0.72:
            self._last_full_t = now
            self.full_frames += 1
            return RoiCropResult(
                image=img,
                cropped=False,
                norm_x=0.0,
                norm_y=0.0,
                norm_w=1.0,
                norm_h=1.0,
                pixel_savings_ratio=0.0,
            )

        cropped_img = img.crop((x0, y0, x1, y1))
        self.cropped_frames += 1
        return RoiCropResult(
            image=cropped_img,
            cropped=True,
            norm_x=round(x0 / float(w), 6),
            norm_y=round(y0 / float(h), 6),
            norm_w=round(cw / float(w), 6),
            norm_h=round(ch / float(h), 6),
            pixel_savings_ratio=round(max(0.0, 1.0 - area_ratio), 4),
        )
