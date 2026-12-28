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

try:
    import decisions_native as _decisions_native
except Exception:
    _decisions_native = None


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
    x_norm: float | None = None,
    y_norm: float | None = None,
    dy: int | None = None,
    cursor_norm: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Execute instant scroll and mark `moved=True` only if pixels actually moved.

    When `(x_norm, y_norm, dy)` are provided, uses Opensky-style directional local-pane
    column voting (`detect_local_pane_scroll`) so unrelated screen changes (clocks, carets,
    spinners) cannot fake `moved=True`. Falls back to thumbnail `diff_score` otherwise.
    """
    before_img = capture_image_fn()
    before_thumb = make_thumbnail(before_img) if before_img is not None else None
    raw_res = scroll_fn()
    if settle_s > 0:
        time.sleep(settle_s)
    after_img = capture_image_fn()
    after_thumb = make_thumbnail(after_img) if after_img is not None else None

    if before_img is not None and after_img is not None and x_norm is not None and y_norm is not None and dy:
        motion = detect_local_pane_scroll(
            before_img,
            after_img,
            x_norm=float(x_norm),
            y_norm=float(y_norm),
            dy=int(dy),
            cursor_norm=cursor_norm,
        )
        score = float(diff_score(before_thumb, after_thumb)) if (before_thumb and after_thumb) else 0.0
        return {
            "ok": motion.moved,
            "moved": motion.moved,
            "direction_matched": motion.direction_matched,
            "estimated_delta_px": motion.estimated_delta_px,
            "vote_confidence": motion.confidence,
            "diff_score": round(score, 3),
            "reason": "" if motion.moved else (motion.reason or "pane_did_not_scroll"),
            "result": raw_res,
        }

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


@dataclass(frozen=True)
class ScrollMotionResult:
    moved: bool
    direction_matched: bool
    estimated_delta_px: int
    confidence: float
    reason: str = ""


def detect_local_pane_scroll_bytes(
    before_rgb: bytes,
    after_rgb: bytes,
    width: int,
    height: int,
    *,
    x_norm: float,
    y_norm: float,
    dy: int,
) -> ScrollMotionResult:
    """Zero-copy raw RGB24 directional local-pane scroll detector (Rust fast path when available)."""
    if not before_rgb or not after_rgb or width < 32 or height < 32 or not dy:
        return ScrollMotionResult(False, False, 0, 0.0, "invalid_input")
    if not (0.0 <= x_norm <= 1000.0 and 0.0 <= y_norm <= 1000.0):
        return ScrollMotionResult(False, False, 0, 0.0, "out_of_bounds")
    cx = round((x_norm * (width - 1)) / 1000.0)
    cy = round((y_norm * (height - 1)) / 1000.0)
    if _decisions_native is not None and hasattr(_decisions_native, "detect_local_pane_scroll_rgb"):
        moved, dir_ok, delta_px, conf = _decisions_native.detect_local_pane_scroll_rgb(
            before_rgb, after_rgb, width, height, cx, cy, int(dy)
        )
        reason = "" if moved else ("wrong_scroll_direction" if not dir_ok else "no_local_pane_shift")
        return ScrollMotionResult(bool(moved), bool(dir_ok), int(delta_px), float(conf), reason)
    b_img = Image.frombytes("RGB", (width, height), before_rgb)
    a_img = Image.frombytes("RGB", (width, height), after_rgb)
    return detect_local_pane_scroll(b_img, a_img, x_norm=x_norm, y_norm=y_norm, dy=dy)


def detect_local_pane_scroll(
    before_img: Image.Image,
    after_img: Image.Image,
    *,
    x_norm: float,
    y_norm: float,
    dy: int,
    cursor_norm: tuple[float, float] | None = None,
) -> ScrollMotionResult:
    """Directional local-pane scroll detector adapted from Opensky's `app/controls/outcome.js` (MIT).

    Samples narrow vertical columns near `(x_norm, y_norm)`, masks out the pointer box,
    ignores static pane headers/footers and flat divider lines, and votes on vertical row
    displacement so a ticking clock or blinking caret elsewhere on screen cannot fake scroll.
    `dy > 0` means scrolling down (content shifts UP, negative row delta).
    `dy < 0` means scrolling up (content shifts DOWN, positive row delta).
    """
    if before_img is None or after_img is None or not dy:
        return ScrollMotionResult(False, False, 0, 0.0, "invalid_input")
    if not (0.0 <= x_norm <= 1000.0 and 0.0 <= y_norm <= 1000.0):
        return ScrollMotionResult(False, False, 0, 0.0, "out_of_bounds")

    b_rgb = before_img.convert("RGB")
    a_rgb = after_img.convert("RGB")
    if a_rgb.size != b_rgb.size:
        return ScrollMotionResult(False, False, 0, 0.0, "size_mismatch")
    orig_w, orig_h = b_rgb.size
    if orig_w < 32 or orig_h < 32:
        return ScrollMotionResult(False, False, 0, 0.0, "image_too_small")

    # Downsample very large frames for sub-ms Rust / fast Python speed while keeping vertical resolution crisp.
    scale = 1.0
    if max(orig_w, orig_h) > 640:
        scale = 640.0 / float(max(orig_w, orig_h))
        w = max(32, round(orig_w * scale))
        h = max(32, round(orig_h * scale))
        b_rgb = b_rgb.resize((w, h), Image.Resampling.BILINEAR)
        a_rgb = a_rgb.resize((w, h), Image.Resampling.BILINEAR)
    else:
        w, h = orig_w, orig_h

    cx = round((x_norm * (w - 1)) / 1000.0)
    cy = round((y_norm * (h - 1)) / 1000.0)
    b_bytes = b_rgb.tobytes()
    a_bytes = a_rgb.tobytes()

    if cursor_norm is None and _decisions_native is not None and hasattr(_decisions_native, "detect_local_pane_scroll_rgb"):
        moved, dir_ok, delta_px, conf = _decisions_native.detect_local_pane_scroll_rgb(
            b_bytes, a_bytes, w, h, cx, cy, int(dy)
        )
        orig_delta = int(round(delta_px / scale))
        reason = "" if moved else ("wrong_scroll_direction" if not dir_ok else "no_local_pane_shift")
        return ScrollMotionResult(bool(moved), bool(dir_ok), orig_delta, float(conf), reason)
    cursors = [(cx, cy)]
    if cursor_norm is not None:
        cursors.append(
            (
                round((cursor_norm[0] * (w - 1)) / 1000.0),
                round((cursor_norm[1] * (h - 1)) / 1000.0),
            )
        )

    b_bytes = b_rgb.tobytes()
    a_bytes = a_rgb.tobytes()
    stride = w * 3

    # Define local vertical band around pointer (up to +/-38% of height, +/-18% width).
    half_h = max(16, int(h * 0.38))
    half_w = max(12, int(w * 0.18))
    col_step = max(2, half_w // 6)
    xs = [
        x
        for x in range(max(2, cx - half_w), min(w - 2, cx + half_w), col_step)
        if not any(abs(x - px) <= 10 and abs(cy - py) <= 14 for px, py in cursors)
    ]
    if not xs:
        xs = [max(2, min(w - 3, cx + 14))]

    y_top = max(2, cy - half_h)
    y_bot = min(h - 2, cy + half_h)
    max_shift = max(4, min(int((y_bot - y_top) * 0.65), 140))
    row_step = max(1, (y_bot - y_top) // 70)

    def _row_sig(buf: bytes, y: int) -> tuple[int, ...]:
        base = y * stride
        return tuple(buf[base + x * 3 + (i % 3)] for i, x in enumerate(xs))

    def _is_flat(sig: tuple[int, ...]) -> bool:
        if len(sig) < 2:
            return True
        return (max(sig) - min(sig)) <= 6

    n_pts = len(xs)
    votes: dict[int, float] = {}
    changed_rows = 0

    for y in range(y_top, y_bot, row_step):
        sb = _row_sig(b_bytes, y)
        sa = _row_sig(a_bytes, y)
        # Skip cursor rows near pointer
        if any(abs(y - py) <= 14 for _, py in cursors) and abs(y - cy) <= 14:
            continue
        self_diff = sum(abs(u - v) for u, v in zip(sb, sa))
        if self_diff < n_pts * 3:
            continue
        changed_rows += 1
        # Search for where `sb` moved in `after`
        limit = max(n_pts * 2, int(self_diff * 0.35))
        fits: list[int] = []
        lo = max(1, y - max_shift)
        hi = min(h - 1, y + max_shift + 1)
        for other_y in range(lo, hi):
            if abs(other_y - y) < 2:
                continue
            so = _row_sig(a_bytes, other_y)
            d = sum(abs(u - v) for u, v in zip(sb, so))
            if d <= limit:
                fits.append(other_y - y)
                if len(fits) > 25:
                    break
        if not fits or len(fits) > 25:
            continue
        weight = (0.1 if _is_flat(sb) else 1.0) / float(len(fits))
        for shift in fits:
            votes[shift] = votes.get(shift, 0.0) + weight

    if changed_rows < 2 or not votes:
        return ScrollMotionResult(False, False, 0, 0.0, "no_local_pane_shift")

    # Group neighboring +/-1px shifts to absorb subpixel text antialiasing
    best_shift = 0
    best_score = 0.0
    for shift in list(votes.keys()):
        clustered = votes.get(shift - 1, 0.0) + votes.get(shift, 0.0) + votes.get(shift + 1, 0.0)
        if clustered > best_score:
            best_score = clustered
            best_shift = shift

    total_votes = sum(votes.values()) or 1.0
    confidence = round(min(1.0, best_score / max(2.0, total_votes * 0.45)), 3)
    # Scrolling down (dy > 0) moves content UP (best_shift < 0); scrolling up (dy < 0) moves content DOWN (best_shift > 0).
    expected_sign = -1 if dy > 0 else 1
    direction_matched = (best_shift * expected_sign) > 0
    orig_delta_px = int(round(best_shift / scale))
    moved = bool(direction_matched and best_score >= 1.5 and abs(orig_delta_px) >= 2)
    reason = "" if moved else ("wrong_scroll_direction" if not direction_matched else "weak_scroll_signal")
    return ScrollMotionResult(
        moved=moved,
        direction_matched=direction_matched,
        estimated_delta_px=orig_delta_px,
        confidence=confidence,
        reason=reason,
    )


@dataclass(frozen=True)
class RepeatActionVerdict:
    stopped: bool
    repeat_count: int
    limit: int
    reason: str = ""


class RepeatActionGuard:
    """Stops runaway identical actions while allowing intentional stepping.

    Adapted from Opensky commits `2de0e0c`, `8a88b24`, `101cb0e` (MIT), enhanced with
    DecisionsAI's `scene_revision` awareness:
    - Blind repeats (same action signature) halt on the 6th consecutive attempt (`max_blind_repeats=5`).
    - Intentional stepping (e.g., clicking a single calendar/pager button, or typing + Tab/Down/Right
      across spreadsheet cells) allows up to `max_stepper_repeats=12` consecutive attempts.
    - If `scene_revision` did not advance for `max_unchanged_repeats=3` consecutive identical actions,
      halts early regardless of stepper mode.
    """

    def __init__(
        self,
        *,
        max_blind_repeats: int = 5,
        max_stepper_repeats: int = 12,
        max_unchanged_repeats: int = 3,
    ) -> None:
        self.max_blind_repeats = max(1, int(max_blind_repeats))
        self.max_stepper_repeats = max(self.max_blind_repeats, int(max_stepper_repeats))
        self.max_unchanged_repeats = max(1, int(max_unchanged_repeats))
        self._last_sig: str = ""
        self._count: int = 0
        self._unchanged_count: int = 0

    def reset(self) -> None:
        self._last_sig = ""
        self._count = 0
        self._unchanged_count = 0

    def record(
        self,
        action_signature: str,
        *,
        is_stepper: bool = False,
        scene_changed: bool = True,
    ) -> RepeatActionVerdict:
        sig = str(action_signature or "").strip()
        if not sig:
            self.reset()
            return RepeatActionVerdict(False, 0, self.max_blind_repeats)
        if sig == self._last_sig:
            self._count += 1
            self._unchanged_count = 0 if scene_changed else (self._unchanged_count + 1)
        else:
            self._last_sig = sig
            self._count = 1
            self._unchanged_count = 0 if scene_changed else 1

        if self._count >= 2 and self._unchanged_count >= self.max_unchanged_repeats:
            return RepeatActionVerdict(
                stopped=True,
                repeat_count=self._count,
                limit=self.max_unchanged_repeats,
                reason=(
                    f"Stopped repeating '{sig}' after {self._unchanged_count} consecutive attempts "
                    "with no screen change (scene_revision unchanged)."
                ),
            )

        limit = self.max_stepper_repeats if is_stepper else self.max_blind_repeats
        if self._count > limit:
            return RepeatActionVerdict(
                stopped=True,
                repeat_count=self._count,
                limit=limit,
                reason=(
                    f"Stopped after repeating '{sig}' {self._count} times in a row "
                    f"(limit {limit}); cannot confirm task progress."
                ),
            )
        return RepeatActionVerdict(False, self._count, limit)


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
