"""Audio-driven per-skin mouth poses. The speech timer owns the clock."""
from __future__ import annotations

import json
import logging
import math
import os
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, List, Optional, Sequence, Tuple

import numpy as np

from distr.core.skin_config import LipSyncConfig

logger = logging.getLogger(__name__)

SILENCE_LEVEL = 0.055
MAX_BUFFERED_SECONDS = 0.12


@dataclass(frozen=True)
class AudioWindow:
    level: float
    low: float
    mid: float
    high: float


@dataclass(frozen=True)
class LipSyncState:
    openness: float = 0.0
    width: float = 0.0
    track: str = "ah"
    step_index: int = 0
    accent: str = ""
    strength: float = 0.0

    @property
    def frame_label(self) -> str:
        return "closed" if self.step_index == 0 else f"{self.track}_{self.step_index}"


def audio_to_mouth_target(
    level: float,
    bands: Optional[Tuple[float, float, float]] = None,
) -> Tuple[float, float]:
    """Map one 20 ms TtsLevelTap window into target ``(openness, width)``."""
    lvl = max(0.0, min(1.0, float(level)))
    if lvl < SILENCE_LEVEL:
        return 0.0, 0.0

    if bands is not None and len(bands) == 3:
        low = max(0.0, float(bands[0]))
        mid = max(0.0, float(bands[1])) / 1.75
        high = max(0.0, float(bands[2])) / 2.80
    else:
        low, mid, high = lvl * 0.65, lvl * 0.55, lvl * 0.20

    energy = max(0.0, min(1.0, (lvl - SILENCE_LEVEL) / (0.42 - SILENCE_LEVEL)))
    total = low + mid + high + 1e-5
    r_low = low / total
    r_mid = mid / total
    r_high = high / total

    openness = max(0.18, min(1.0, (energy ** 0.78) * (0.85 + 0.45 * r_mid - 0.18 * r_high)))
    width = max(-1.0, min(1.0, (r_high * 2.1 + r_mid * 0.45 - r_low * 1.45) * 1.85))
    return round(openness, 4), round(width, 4)


class _SpringAxis:
    def __init__(self, freq_hz: float = 5.2, damping: float = 0.88) -> None:
        self.pos = 0.0
        self.vel = 0.0
        self._omega = 2.0 * math.pi * freq_hz
        self._zeta = damping

    def reset(self) -> None:
        self.pos = 0.0
        self.vel = 0.0

    def step(self, target: float, dt: float) -> float:
        remaining = max(0.001, min(0.10, float(dt)))
        while remaining > 1e-6:
            h = min(remaining, 1.0 / 120.0)
            accel = (self._omega * self._omega) * (target - self.pos) - (
                2.0 * self._zeta * self._omega * self.vel
            )
            self.vel += accel * h
            self.pos += self.vel * h
            remaining -= h
        return self.pos


# Source indices for the installed 121-frame, 24 fps idle clips. Preserve
# the drawn transitions, skipping only redundant closed/half-open poses.
_BLINK_STEPS = {
    "hayley": {14: 30, 32: 34, 83: 87},
    "ninja": {59: 62, 62: 77, 77: 82, 82: 86, 86: 89},
    "anime-heroine": {14: 16, 17: 22, 23: 25, 25: 28},
    "rusty": {16: 19, 83: 85},
    "superhero": {8: 10},
    "kung-fu-fighter": {81: 83},
    "eric": {102: 104, 104: 107},
    "tarzan": {74: 76},
    "layla": {80: 82},
}


def phone_target(phone):
    """Approximate IPA with the available jaw, rounded and spread tracks."""
    if phone in "pbm.,!?;:…":
        return 0.0, 0.0
    if phone in "fvθðsz":
        return 0.16, 0.5
    if phone in "ʃʒɹ":
        return 0.24, -0.12
    if phone in "uwʊoɔɒ":
        return 0.53, -0.9
    if phone in "iɪejɛæ":
        return 0.54, 0.85
    if phone in "aɑɐʌ":
        return 0.86, 0.0
    if phone in "əɜɚ":
        return 0.43, 0.0
    return 0.2, 0.0


def _ease(value):
    x = max(0., min(1., value))
    return x * x * (3 - 2 * x)


def _articulation(phone):
    """Jaw, spread, detail. A space can be a short break inside a phrase."""
    if phone == " ":
        return .09, 0., ""
    if phone in "fv":
        return .17, .23, "dental"
    if phone in "θð":
        return .21, .15, "dental"
    if phone in "sz":
        return .14, .52, "narrow"
    if phone in "ʃʒ":
        return .21, -.23, "narrow"
    if phone in "tdnl":
        return .19, .19, "parted"
    if phone in "ɹɚɜə":
        return .30, -.08 if phone == "ɹ" else 0., "soft"
    if phone in "wuʊ":
        return .35, -.92, ""
    if phone in "oɔɒ":
        return .59, -.72, ""
    if phone in "iɪj":
        return .37, .86, ""
    if phone in "ɛeæ":
        return .58, .58, ""
    opening, width = phone_target(phone)
    return opening * .72, width, ""


class MouthMotionGraph:
    """Strict 1-step-per-frame motion-graph player over contiguous mouth tracks."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.soft_speech = False
        self._phones = deque(maxlen=8192)
        self._windows = deque(maxlen=8192)
        self.current_phone = ""
        self._queue: Deque[AudioWindow] = deque()
        self._hop_sec = 0.020
        self._last_pop_at: Optional[float] = None
        self._last_step_at: Optional[float] = None
        self._sample_at: Optional[float] = None
        self._quiet_since: Optional[float] = None
        self._latest_window: Optional[AudioWindow] = None
        self._latest_window_at: float = 0.0
        self._target_open = 0.0
        self._target_width = 0.0
        self._open_spring = _SpringAxis(freq_hz=10.5, damping=0.98)
        self._width_spring = _SpringAxis(freq_hz=9.0, damping=0.92)
        self._track_lengths: Dict[str, int] = {"ah": 8, "oh": 8, "ee": 6}
        self._active_track: str = "ah"
        self._step_index: int = 0
        self._state = LipSyncState()

    @property
    def state(self) -> LipSyncState:
        return self._state

    def set_track_lengths(self, lengths: Dict[str, int]) -> None:
        if lengths:
            self._track_lengths = {k: max(1, int(v)) for k, v in lengths.items()}
            if self._active_track not in self._track_lengths:
                self._active_track = next(iter(self._track_lengths))
            self._step_index = min(self._step_index, self._track_lengths[self._active_track] - 1)

    def schedule_phones(self, start, phones):
        self._phones.extend((start + a, start + b, phone) for a, b, phone in phones)

    def reset(self, *, keep_timing=False) -> LipSyncState:
        if not keep_timing:
            self._phones.clear()
            self._windows.clear()
        self.current_phone = ""
        self._queue.clear()
        self._last_pop_at = None
        self._last_step_at = None
        self._sample_at = None
        self._quiet_since = None
        self._latest_window = None
        self._latest_window_at = 0.0
        self._target_open = 0.0
        self._target_width = 0.0
        self._open_spring.reset()
        self._width_spring.reset()
        self._active_track = "ah" if "ah" in self._track_lengths else next(iter(self._track_lengths))
        self._step_index = 0
        self._state = LipSyncState(0.0, 0.0, self._active_track, 0)
        return self._state

    def push_levels(
        self,
        levels: Sequence[float],
        bands: Optional[Sequence[Sequence[float]]] = None,
        hop_ms: int = 20,
        play_at: Optional[float] = None,
    ) -> None:
        if not levels:
            return
        self._hop_sec = max(0.005, min(0.100, float(hop_ms) / 1000.0))
        now = self._clock()
        if not self._queue:
            # The first measurement already covers one completed audio hop.
            # Retain fractional time between adjacent batches.
            if self._last_pop_at is None or now-self._last_pop_at > 2*self._hop_sec:
                self._last_pop_at = now - min(len(levels), 2) * self._hop_sec
        for idx, raw_level in enumerate(levels):
            lvl = float(raw_level)
            if bands is not None and idx < len(bands) and len(bands[idx]) == 3:
                b = bands[idx]
                w = AudioWindow(lvl, float(b[0]), float(b[1]), float(b[2]))
            else:
                w = AudioWindow(lvl, lvl * 0.65, lvl * 0.80, lvl * 0.30)
            if play_at is None:
                self._queue.append(w)
            else:
                self._windows.append((play_at + idx * self._hop_sec, w))

        max_items = max(len(levels), 6, int(round(MAX_BUFFERED_SECONDS / self._hop_sec)))
        while len(self._queue) > max_items:
            self._queue.popleft()

    def _desired_track(self, width: float) -> str:
        if width <= -0.25 and "oh" in self._track_lengths:
            return "oh"
        if width >= 0.32 and "ee" in self._track_lengths:
            return "ee"
        if "ah" in self._track_lengths:
            return "ah"
        return next(iter(self._track_lengths))

    def _timed_speech(self, t, live_sample: Optional[AudioWindow] = None, dt: float = 1.0 / 24.0):
        """Sample overlapping gestures on the audio clock, independent of GUI ticks."""
        while self._phones and self._phones[0][1] <= t - .065:
            self._phones.popleft()
        if not self._phones or self._phones[0][0] > t + .070:
            return None

        jaw = spread = strength = jaw_weight = 0.
        seal = 1.
        accent = ""
        self.current_phone = ""
        for start, end, phone in self._phones:
            if start > t + .070:
                break
            if start <= t < end:
                self.current_phone = phone
            # Integrate a smooth window over the actual duration. Lip corners
            # anticipate vowels earlier than the jaw, even across short stops.
            weight = _ease((t - start + .055) / .100) - _ease((t - end + .055) / .100)
            width = _ease((t - start + .070) / .115) - _ease((t - end + .070) / .115)
            opening, stretch, detail = _articulation(phone)
            # A long final consonant can include the sentence pause. Fade
            # only that gesture, leaving the next vowel free to anticipate.
            if self._quiet_since is not None and end - start > .16 and phone in "szfvʃʒ":
                weight *= 1. - _ease((t - self._quiet_since - .055) / .060)
            jaw += weight * opening
            jaw_weight += max(0.0, weight)
            spread += width * stretch
            if detail and weight > strength:
                accent, strength = detail, weight
            if phone in "pbm":
                # Reach contact by onset even for a single 25 ms encoder tick.
                seal = min(seal, .76 * _ease(max(start - t, t - end) / .078))
        # Normalize overlapping vowel anticipation windows so diphthongs / adjacent
        # open vowels blend smoothly instead of summing past 1.0 and over-dropping the jaw.
        if jaw_weight > 1.0:
            jaw /= jaw_weight
        jaw = max(0.0, min(0.72, jaw, seal))
        spread = min(1., max(-1., spread))

        # Non-verbal prosody (chuckles, laughter, sighs, gasps) produces no
        # speech phonemes so fish_phones marks those spans with "." (silence).
        # When live audio energy is clearly audible during a pause/gap marker,
        # drive the jaw and lip spread smoothly from the acoustic level instead
        # of leaving the face frozen neutral.
        if (
            self.current_phone in ("", ".", " ")
            and jaw < 0.08
            and live_sample is not None
            and live_sample.level >= 0.035
        ):
            aud_open, aud_width = audio_to_mouth_target(
                live_sample.level, (live_sample.low, live_sample.mid, live_sample.high)
            )
            aud_open = max(0.0, min(1.0, aud_open * (0.48 + 0.17 * live_sample.level)))
            aud_width = max(0.0, min(1.0, aud_width))
            smooth_dt = dt * 0.56
            jaw = max(jaw, max(0.0, min(1.0, self._open_spring.step(aud_open, smooth_dt))))
            spread = max(spread, max(0.0, min(1.0, self._width_spring.step(aud_width, smooth_dt))))
        else:
            self._open_spring.reset()
            self._width_spring.reset()

        track = self._desired_track(spread)
        step = round(jaw * (self._track_lengths[track] - 1))
        self._active_track, self._step_index = track, step
        self._state = LipSyncState(jaw, spread, track, step, accent, strength * seal)
        return self._state

    def advance(self, now: Optional[float] = None) -> LipSyncState:
        t = self._clock() if now is None else float(now)
        dt = 1.0 / 24.0 if self._last_step_at is None else max(0.004, min(0.08, t - self._last_step_at))
        self._last_step_at = t

        sample: Optional[AudioWindow] = None
        # The native audio queue can run seconds ahead of audible output.
        # Anticipate the spring and display latency by about one video frame.
        cursor = t + 0.040
        while self._windows and self._windows[0][0] <= cursor:
            stamp, sample = self._windows.popleft()
            self._latest_window = sample
            self._latest_window_at = stamp
            if self.soft_speech:
                if sample.level >= .026:
                    self._quiet_since = None
                elif self._quiet_since is None:
                    self._quiet_since = stamp
        live_sample = (
            sample
            if sample is not None
            else (self._latest_window if (self._latest_window is not None and (t - self._latest_window_at) <= 0.12) else None)
        )
        scheduled_sample = sample is not None
        if self.soft_speech and self._phones:
            timed = self._timed_speech(t, live_sample=live_sample, dt=dt)
            if timed is not None:
                self._target_open = self._target_width = 0.
                return timed
        while self._phones and self._phones[0][1] <= cursor:
            self._phones.popleft()
        self.current_phone = ""
        if self._phones and self._phones[0][0] <= cursor:
            self.current_phone = self._phones[0][2]
            if self.current_phone in (".", " ") and live_sample is not None and live_sample.level >= 0.035:
                self._target_open, self._target_width = audio_to_mouth_target(
                    live_sample.level, (live_sample.low, live_sample.mid, live_sample.high)
                )
            elif self.current_phone == " ":
                self._target_open = min(self._target_open, 0.12)
            else:
                self._target_open, self._target_width = phone_target(self.current_phone)
            self._sample_at = t
        elif sample is not None:
            self._sample_at = t
            self._target_open, self._target_width = audio_to_mouth_target(
                sample.level, (sample.low, sample.mid, sample.high)
            )
        elif self._queue:
            if self._last_pop_at is None:
                self._last_pop_at = t
                sample = self._queue.popleft()
            else:
                elapsed = max(0.0, t - self._last_pop_at)
                steps = int((elapsed + 1e-9) / self._hop_sec)
                if steps <= 0:
                    if self._step_index == 0:
                        sample = self._queue[0]
                else:
                    # Preserve short consonants when several windows arrive
                    # together. Let the louder window drive the mouth shape.
                    sample = max((self._queue.popleft() for _ in range(min(steps, len(self._queue)))),
                                 key=lambda window: window.level)
                    self._last_pop_at = t if not self._queue else (
                        self._last_pop_at + steps * self._hop_sec
                    )
            if sample is not None:
                self._sample_at = t
                self._target_open, self._target_width = audio_to_mouth_target(
                    sample.level, (sample.low, sample.mid, sample.high)
                )
        elif self._sample_at is None or t - self._sample_at >= max(0.065, 2*self._hop_sec):
            # A gap between 40 ms batches is not silence. Actual silent windows
            # still close the mouth immediately, as does the TTS stop event.
            self._target_open = 0.0
            self._target_width = 0.0

        if (self.soft_speech or scheduled_sample) and not self.current_phone and sample is not None:
            # Bass energy alone cannot distinguish a rounded vowel from a
            # voiced consonant. Reserve puckering for explicit phoneme cues.
            self._target_width = max(0.0, self._target_width)
            if self.soft_speech:
                # Keep headroom above the generic meter's saturation point.
                # Loud vowels should still articulate, not pin the jaw open.
                self._target_open *= .48 + .17 * sample.level
                self._target_width *= .72
            else:
                self._target_open *= .84

        # Audio-only speech arrives in 40 ms batches. Slow both springs
        # together so a single loud window cannot snap the mouth open.
        if self.soft_speech:
            dt *= .56
        o = max(0.0, min(1.0, self._open_spring.step(self._target_open, dt)))
        w = max(-1.0, min(1.0, self._width_spring.step(self._target_width, dt)))
        if o < (0.015 if self.soft_speech else 0.07) and self._target_open == 0.0:
            o = 0.0

        if self.current_phone:
            # Keep a consonant closure even when it lasts only one encoder tick.
            if self.current_phone in "pbm":
                o = 0.0
            w = self._target_width
        desired_track = self._desired_track(w)
        if self.current_phone and desired_track != self._active_track and self._step_index > 1:
            o = min(o, 0.18)
        # Rule 2: Only switch tracks when mouth is closed or barely parted (step <= 1)
        # so we NEVER flash directly from wide AH to puckered OH in 1 frame!
        if desired_track != self._active_track and self._step_index <= 1:
            self._active_track = desired_track

        max_step = max(0, self._track_lengths.get(self._active_track, 1) - 1)
        # A small dead band avoids flutter around rounding boundaries.
        target_step = int(round(o * max_step))
        if abs(o * max_step - self._step_index) < 0.68:
            target_step = self._step_index

        # Rule 1: Strict 1-step-per-frame continuity along real consecutive Kling frames!
        if target_step > self._step_index:
            self._step_index += 1
        elif target_step < self._step_index:
            self._step_index -= 1
        self._step_index = max(0, min(max_step, self._step_index))

        self._state = LipSyncState(round(o, 4), round(w, 4), self._active_track, self._step_index)
        return self._state


class FaceAnchorTracker:
    """Lightweight per-frame micro-tracker that locks the mouth to head motion."""

    def __init__(self, max_cache: int = 256) -> None:
        self.nose_only = False
        self.track_closed_lips = False
        self._max_cache = max_cache
        self._ref_patch: Optional[np.ndarray] = None
        self._ref_origin: Tuple[int, int] = (0, 0)
        self._ref_size: Tuple[int, int] = (0, 0)
        self._cache: OrderedDict[int, Tuple[float, float]] = OrderedDict()

    def reset(self) -> None:
        self._ref_patch = None
        self._ref_origin = (0, 0)
        self._ref_size = (0, 0)
        self._cache.clear()

    def offset_for_pixmap(self, pixmap, anchor_x, anchor_y):
        # The same source frame is painted many times between video ticks.
        key = int(pixmap.cacheKey())
        if key in self._cache:
            return self._cache[key]
        gray = _qpixmap_to_gray(pixmap)
        if gray is None:
            return 0.0, 0.0
        return self.offset_for_frame(gray, key, anchor_x, anchor_y)

    def offset_for_frame(
        self,
        frame_gray: np.ndarray,
        cache_key: int,
        anchor_x: float,
        anchor_y: float,
    ) -> Tuple[float, float]:
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            return cached

        h, w = frame_gray.shape[:2]
        if h < 48 or w < 48:
            return (0.0, 0.0)

        if self._ref_patch is None or self._ref_size != (w, h):
            px0 = max(4, int(round((anchor_x - 0.11) * w)))
            px1 = min(w - 4, int(round((anchor_x + 0.11) * w)))
            # Avoid following blinking eyelids and the baked idle smile.
            if self.track_closed_lips:
                # Transparent mouth layers leave the neutral lips visible on
                # the raw plate. Track those directly, excluding blinking eyes.
                px0 = max(0, round((anchor_x - .078) * w))
                px1 = min(w, round((anchor_x + .078) * w))
                py0 = max(0, round((anchor_y - .060) * h))
                py1 = min(h, round((anchor_y + .034) * h))
            elif self.nose_only:
                px0 = int(round((anchor_x - .058) * w))
                px1 = int(round((anchor_x + .058) * w))
                py0 = int(round((anchor_y - .105) * h))
                py1 = int(round((anchor_y - .034) * h))
            else:
                py0 = max(4, int(round((anchor_y - 0.14) * h)))
                py1 = min(h - 4, int(round((anchor_y - 0.025) * h)))
            if px1 - px0 < 12 or py1 - py0 < 10:
                return (0.0, 0.0)
            self._ref_patch = frame_gray[py0:py1, px0:px1].copy()
            self._ref_origin = (px0, py0)
            self._ref_size = (w, h)
            self._cache.clear()
            self._cache[cache_key] = (0.0, 0.0)
            return (0.0, 0.0)

        try:
            ph, pw = self._ref_patch.shape[:2]
            ox, oy = self._ref_origin
            margin = max(6, int(round(0.03 * min(w, h))))
            sx0 = max(0, ox - margin)
            sy0 = max(0, oy - margin)
            sx1 = min(w, ox + pw + margin)
            sy1 = min(h, oy + ph + margin)
            search = frame_gray[sy0:sy1, sx0:sx1]
            if search.shape[0] < ph or search.shape[1] < pw:
                return (0.0, 0.0)

            import cv2
            res = cv2.matchTemplate(search, self._ref_patch, cv2.TM_CCOEFF_NORMED)
            _min_v, max_v, _min_l, max_l = cv2.minMaxLoc(res)
            min_conf = 0.78 if self.nose_only else 0.72
            if max_v < min_conf:
                offset = (0.0, 0.0)
            else:
                # Fit the correlation peak between pixel centres. Integer
                # rounding made small muzzle translations jump by a full pixel.
                def peak(line, index):
                    if 0 < index < len(line) - 1:
                        left, centre, right = map(float, line[index - 1:index + 2])
                        curvature = 2 * centre - left - right
                        if curvature > 1e-6:
                            return index + .5 * (right - left) / curvature
                    return index

                x, y = max_l
                dx = (sx0 + peak(res[y], x) - ox) / w
                dy = (sy0 + peak(res[:, x], y) - oy) / h
                max_dy = 0.016 if self.nose_only else 0.03
                offset = (max(-0.03, min(0.03, dx)), max(-max_dy, min(max_dy, dy)))
        except Exception:
            offset = (0.0, 0.0)

        self._cache[cache_key] = offset
        while len(self._cache) > self._max_cache:
            self._cache.popitem(last=False)
        return offset


def _qpixmap_to_gray(pixmap) -> Optional[np.ndarray]:
    from PySide6.QtGui import QImage

    img = pixmap.toImage().convertToFormat(QImage.Format.Format_Grayscale8)
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return None
    bpl = img.bytesPerLine()
    ptr = img.bits()
    if hasattr(ptr, "setsize"):
        ptr.setsize(h * bpl)
    buf = np.frombuffer(memoryview(ptr)[: h * bpl], dtype=np.uint8).reshape((h, bpl))
    return buf[:, :w].copy()


def _isolate_articulation(pm, rest, skin):
    """Keep the authored mouth inside a fixed feathered aperture at every scale."""
    from PySide6.QtGui import QImage, QPixmap

    if pm.size() != rest.size():
        return pm

    def pixels(source):
        image = source.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        return np.frombuffer(image.constBits(), np.uint8).reshape(
            image.height(), image.width(), 4
        ).copy()

    pose, base = pixels(pm), pixels(rest)
    h, w = pose.shape[:2]
    y, x = np.mgrid[:h, :w]
    x = (x + .5) / w - .5
    y = (y + .5) / h
    # The lower lip needs more space below the seam than the upper lip.
    # No portion of the nose, cheeks, or outer chin should ride the jaw.
    if skin == "hayley":
        centre, rx, top, bottom = .415, .391, .21, .51
    elif skin == "ninja":
        centre, rx, top, bottom = .60, .43, .19, .26
    elif skin == "kung-fu-fighter":
        centre, rx, top, bottom = .51, .35, .12, .255
    elif skin == "headphone-llama":
        centre, rx, top, bottom = .51, .35, .16, .33
    else:
        centre, rx, top, bottom = .51, .36, .15, .34
    radius = (x / rx)**2 + ((y - centre) / np.where(y < centre, top, bottom))**2
    edge = np.clip((1 - radius) * 4, 0, 1)
    # Keep skin exposed around the mouth. At the edge of the lip, ease
    # pose-specific colour back toward the neutral drawing before compositing.
    mix = np.clip((1 - radius) * 2.8, 0, 1)[:, :, None]
    if skin == "hayley":
        # Neutralize the original corners even on rounded vowels. Restore
        # line contrast in the drawings before interpolation and downscaling.
        import cv2
        for drawing in (pose, base):
            rgb = drawing[:, :, :3]
            blur = cv2.GaussianBlur(rgb, (0, 0), 1.8)
            rgb[:] = cv2.addWeighted(rgb, 1.48, blur, -.48, 0)
        base[:, :, 3] = np.maximum(base[:, :, 3], np.rint(255 * edge))
    if skin == "kung-fu-fighter":
        # The original open-jaw frames paint light skin over the chin shadow.
        # Retain the shadow below the teeth as the darker oral cavity opens.
        lower = y >= .62
        pose[lower, :3] = np.minimum(pose[lower, :3], base[lower, :3])
    pose[:, :, :3] = np.rint(mix * pose[:, :, :3] + (1 - mix) * base[:, :, :3])
    pose[:, :, 3] = np.rint(base[:, :, 3] * edge)
    return QPixmap.fromImage(QImage(pose.data, w, h, 4*w, QImage.Format.Format_RGBA8888).copy())


# Calibrate the travel of shallow drawings without altering phone timing.
_JAW_TRAVEL = {
    "eric": 1.34, "anime-heroine": 1.25, "kung-fu-fighter": 1.40,
    "layla": 1.45, "potato": 1.45, "rusty": 1.45, "tarzan": 1.33,
    "superhero": 1.16,
}


class AvatarLipSync:
    """Reusable per-window contiguous motion-graph lip-sync controller."""

    def __init__(self, on_viseme_changed: Optional[Callable[[], None]] = None) -> None:
        self._config: Optional[LipSyncConfig] = None
        self._skin_folder: str = ""
        self._skin_timing = False
        self._avatars_dir: str = ""
        self._active_hook: str = "idle"
        self._tracks: Dict[str, List[object]] = {}  # track -> list[QPixmap]
        self._accents = {}
        self._blends = {}
        self._blend_pixels = {}
        self._tracking_clip = ""
        self._idle_clip = False
        self._graph = MouthMotionGraph()
        self._tracker = FaceAnchorTracker()
        self._on_viseme_changed = on_viseme_changed
        self._last_emitted_label: str = "closed"
        self._timer = None

    @property
    def enabled(self) -> bool:
        return bool(self._config and self._config.enabled)

    @property
    def is_active(self) -> bool:
        return self.enabled and (self._active_hook in self._config.hooks)

    @property
    def state(self) -> LipSyncState:
        return self._graph.state

    def configure(
        self,
        skin_folder: str,
        config: Optional[LipSyncConfig],
        avatars_dir: str,
    ) -> None:
        self._active_hook = "idle"
        if self._skin_folder != skin_folder and self._skin_timing:
            self._graph.reset()
            self._skin_timing = False
        self._skin_folder = skin_folder
        self._config = config
        self._avatars_dir = avatars_dir
        self._tracks.clear()
        self._accents.clear()
        self._blends.clear()
        self._blend_pixels.clear()
        self._graph.soft_speech = True
        self._tracker.nose_only = skin_folder == "hayley"
        self._tracker.track_closed_lips = False
        self._tracker.reset()
        self._tracking_clip = ""
        self._idle_clip = False
        self._graph.reset(keep_timing=True)
        self._last_emitted_label = "closed"
        self._stop_timer()

        if config is None or not config.enabled:
            return

        from PySide6.QtGui import QPixmap

        skin_dir = os.path.join(avatars_dir, skin_folder)
        tracks_json = os.path.join(skin_dir, "mouths", "tracks.json")
        transparent_layers = False
        if os.path.isfile(tracks_json):
            try:
                data = json.loads(open(tracks_json, encoding="utf-8").read())
                transparent_layers = data.get("transparent_layers") is True
                for tname, files in (data.get("tracks") or {}).items():
                    pms = []
                    for fname in files:
                        p = os.path.join(skin_dir, "mouths", fname)
                        if os.path.isfile(p):
                            pm = QPixmap(p)
                            if not pm.isNull():
                                pms.append(pm)
                    if pms:
                        self._tracks[str(tname)] = pms
            except Exception as exc:
                logger.warning("[LIPSYNC] Failed to load %s: %s", tracks_json, exc)

        if self._graph.soft_speech and self._tracks:
            # Additional articulations from this skin's own registered mouth bank.
            for key, file in (("dental", "fv.png"), ("narrow", "bank_03_ee_1.png"),
                              ("soft", "bank_02_ah_1.png"), ("parted", "small.png")):
                pm = QPixmap(os.path.join(skin_dir, "mouths", file))
                if not pm.isNull():
                    self._accents[key] = pm

        if self._tracks:
            self._tracker.track_closed_lips = transparent_layers
            if not transparent_layers:
                rest = (self._tracks.get("ah") or next(iter(self._tracks.values())))[0]
                for name, track in self._tracks.items():
                    self._tracks[name] = [_isolate_articulation(pm, rest, skin_folder) for pm in track]
                for name, pm in self._accents.items():
                    self._accents[name] = _isolate_articulation(pm, rest, skin_folder)
            self._graph.set_track_lengths({k: len(v) for k, v in self._tracks.items()})
            logger.info(
                "[LIPSYNC] Loaded motion-graph tracks for skin=%s: %s",
                skin_folder,
                {k: len(v) for k, v in self._tracks.items()},
            )

    def effective_animation(self, hook_name: str, default_animation: str) -> str:
        if (
            self.enabled
            and self._config is not None
            and hook_name in self._config.hooks
            and self._config.base_animation
        ):
            return self._config.base_animation
        return default_animation

    def schedule_phones(self, start, phones, *, skin=None):
        if skin and skin != self._skin_folder:
            return
        self._skin_timing = bool(skin)
        self._graph.schedule_phones(start, phones)

    def set_active_hook(self, hook_name: str) -> None:
        self._active_hook = hook_name
        if self.is_active:
            self._start_timer()
        else:
            self._stop_timer()
            self._graph.reset(keep_timing=True)
            self._last_emitted_label = "closed"

    def push_levels(
        self,
        levels: Sequence[float],
        bands: Optional[Sequence[Sequence[float]]] = None,
        hop_ms: int = 20,
        play_at: Optional[float] = None,
    ) -> None:
        if not self.is_active:
            return
        self._graph.push_levels(levels, bands=bands, hop_ms=hop_ms, play_at=play_at)
        if self.is_active:
            self._start_timer()

    def reset(self) -> None:
        self._stop_timer()
        self._graph.reset()
        self._last_emitted_label = "closed"

    def reset_tracking(self, clip_path="") -> None:
        self._tracking_clip = clip_path
        self._idle_clip = (os.path.basename(clip_path) == "idle.webm"
                           and os.path.basename(os.path.dirname(clip_path)) == self._skin_folder)
        self._tracker.reset()

    def prime_tracking(self, pixmap) -> None:
        # Calibrate against the first idle frame even when speech starts later.
        if not self.enabled or not self._config.track_face or self._tracker._ref_patch is not None:
            return
        gray = _qpixmap_to_gray(pixmap)
        if gray is not None:
            self._tracker.offset_for_frame(gray, int(pixmap.cacheKey()),
                                           self._config.anchor_x, self._config.anchor_y)

    def bind_clip_frames(self, clip_path: str, frames: Sequence) -> None:
        # A gesture may be cached mid-nod. Register its neutral first frame,
        # and ignore notifications from unrelated background preloads.
        if (frames and self.enabled and (os.path.basename(clip_path) == self._config.base_animation
                or (self._skin_folder == "jack" and clip_path == self._tracking_clip))
                and os.path.basename(os.path.dirname(clip_path)) == self._skin_folder):
            self._tracker.reset()
            self.prime_tracking(frames[0])

    def step_frame(self, current_index: int, num_frames: int, steps: int = 1) -> int:
        if self._idle_clip and num_frames == 121 and self._skin_folder in _BLINK_STEPS:
            jumps = _BLINK_STEPS[self._skin_folder]
            for _ in range(max(1, steps) % (num_frames - sum(b - a - 1 for a, b in jumps.items()))):
                current_index = jumps.get(current_index, (current_index + 1) % num_frames)
            return current_index
        return (current_index + max(1, steps)) % max(1, num_frames)

    def _pose(self, state):
        # Use one normalized jaw position across tracks of different lengths.
        # Quantization bounds the repaint rate and keeps the cache reusable.
        jaw = min(1., state.openness * _JAW_TRAVEL.get(self._skin_folder, 1.))
        return ("ah", round(jaw * 28), round(state.width * 8),
                state.accent, round(state.strength * 6))

    def _mouth_pixmap(self, state):
        track, quarter, spread, accent, strength = key = self._pose(state)
        quarter = max(0, min(28, int(quarter)))
        neutral = self._tracks.get("ah") or next(iter(self._tracks.values()))
        if not quarter:
            return neutral[0]
        if key in self._blends:
            return self._blends[key]

        from PySide6.QtGui import QImage, QPixmap

        # All drawings share the same fixed aperture. Mix premultiplied
        # pixels once, including fractional jaw, lip spread and consonants.
        layers = []
        def add_track(name, weight):
            frames = self._tracks.get(name) or neutral
            idx, frac = divmod(quarter * (len(frames) - 1), 28)
            if weight:
                layers.append((frames[idx], weight * (28 - frac)))
                if frac:
                    layers.append((frames[idx + 1], weight * frac))

        detail = min(strength, 2 * quarter) if accent in self._accents else 0
        add_track("ah", (8 - abs(spread)) * (8 - detail))
        add_track("ee" if spread > 0 else "oh", abs(spread) * (8 - detail))
        if detail:
            layers.append((self._accents[accent], detail * 8 * 28))
        base = layers[0][0]
        if len(layers) == 1:
            return base
        fmt = QImage.Format.Format_RGBA8888_Premultiplied
        # Only the current skin's fixed track and accent images are cached.
        # Reuse their premultiplied pixels across intermediate poses.
        total = None
        for pm, weight in layers:
            if pm.size() != base.size():
                return base
            source = pm.cacheKey()
            pixels = self._blend_pixels.get(source)
            if pixels is None:
                im = pm.toImage().convertToFormat(fmt)
                pixels = np.frombuffer(im.constBits(), np.uint8).astype(np.uint32)
                self._blend_pixels[source] = pixels
            if total is None:
                total = pixels * weight
            else:
                total += pixels * weight
        scale = 8 * 8 * 28
        total += scale // 2
        total //= scale
        buf = total.astype(np.uint8)
        result = QPixmap.fromImage(QImage(
            buf.data, base.width(), base.height(), base.width()*4, fmt
        ).copy())
        if len(self._blends) >= 128:
            self._blends.pop(next(iter(self._blends)))
        self._blends[key] = result
        return result

    def composite_frame(self, pixmap, *, advance: bool = False):
        """Composite the current contiguous motion-graph mouth frame onto *pixmap*."""
        if not self.is_active or self._config is None or pixmap.isNull() or not self._tracks:
            return pixmap

        state = self._graph.advance() if advance else self._graph.state

        mouth_pm = self._mouth_pixmap(state)

        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QPainter, QPixmap

        w, h = pixmap.width(), pixmap.height()
        if w <= 0 or h <= 0:
            return pixmap

        dx, dy = (0.0, 0.0)
        if self._config.track_face:
            dx, dy = self._tracker.offset_for_pixmap(
                pixmap, self._config.anchor_x, self._config.anchor_y
            )

        cx = (self._config.anchor_x + dx) * w
        cy = (self._config.anchor_y + dy) * h
        bw = self._config.width * w
        bh = self._config.height * h

        out = QPixmap(pixmap)
        # Coordinates above are physical pixels. QPainter normally interprets
        # them as logical points, moving the patch off the face on Retina.
        out.setDevicePixelRatio(1.0)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(cx - bw * 0.5, cy - bh * 0.5, bw, bh)
        if self._skin_folder == "jack" and bw < mouth_pm.width() / 2:
            # A single bilinear sample can miss the entire tooth line on a
            # 112px avatar. Integrate the transparent drawing over each pixel,
            # keeping the fractional tracking offset and the beard underneath.
            from PySide6.QtCore import Qt
            bounds = rect.toAlignedRect()
            layer = QPixmap(bounds.size() * 4)
            layer.fill(Qt.GlobalColor.transparent)
            brush = QPainter(layer)
            brush.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            brush.scale(4, 4)
            brush.translate(-bounds.x(), -bounds.y())
            brush.drawPixmap(rect, mouth_pm, QRectF(mouth_pm.rect()))
            brush.end()
            painter.drawPixmap(bounds.topLeft(), layer.scaled(
                bounds.size(), Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation))
        else:
            painter.drawPixmap(rect, mouth_pm, QRectF(mouth_pm.rect()))
        painter.end()
        out.setDevicePixelRatio(pixmap.devicePixelRatio())
        return out

    def _start_timer(self) -> None:
        if self._on_viseme_changed is None:
            return
        if self._timer is None:
            from PySide6.QtCore import QTimer, Qt

            self._timer = QTimer()
            self._timer.setTimerType(Qt.TimerType.PreciseTimer)
            self._timer.setInterval(10)  # Six increments take 60 ms. Repaint only on change.
            self._timer.timeout.connect(self._on_tick)
        if not self._timer.isActive():
            self._timer.start()

    def _stop_timer(self) -> None:
        if self._timer is not None and self._timer.isActive():
            self._timer.stop()

    def _on_tick(self) -> None:
        if not self.is_active:
            self._stop_timer()
            return
        state = self._graph.advance()
        label = self._pose(state)
        if label != self._last_emitted_label:
            self._last_emitted_label = label
            if self._on_viseme_changed is not None:
                self._on_viseme_changed()
