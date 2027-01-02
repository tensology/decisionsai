"""WebMPlayer — WebM playback with ping-pong looping via frame extraction.

Extracts frames from WebM files using imageio (or cv2 as fallback), stores
them as QPixmap objects, and uses a QTimer to drive a ping-pong loop
(forward 0→N-1, then backward N-1→0, repeat).

Requirements: 4.3, 4.4, 4.5
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from math import ceil, isfinite
from threading import Event
from typing import List, Tuple

from PySide6.QtCore import QObject, QRunnable, QSize, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QImage, QPixmap

from distr.gui.oracle.avatar_matte import clear_avatar_matte


# ---------------------------------------------------------------------------
# Pure ping-pong logic (testable without Qt)
# ---------------------------------------------------------------------------


def advance_pingpong(
    current_index: int,
    num_frames: int,
    forward: bool,
) -> Tuple[int, bool]:
    """Advance the ping-pong frame index by one step.

    Returns ``(new_index, new_forward)`` where *new_forward* indicates the
    updated direction.

    For a single frame (num_frames == 1), the index always stays at 0.
    For two or more frames the index bounces: 0→1→…→N-1→N-2→…→0→1→…
    """
    if num_frames <= 1:
        return (0, True)

    if forward:
        next_index = current_index + 1
        if next_index >= num_frames:
            # Hit the end — reverse direction
            return (num_frames - 2, False)
        return (next_index, True)
    else:
        next_index = current_index - 1
        if next_index < 0:
            # Hit the start — reverse direction
            return (1, True)
        return (next_index, False)


# ---------------------------------------------------------------------------
# Frame extraction helpers
# ---------------------------------------------------------------------------

_DEFAULT_FPS = 24


def elapsed_frame_steps(
    last_advance_at: float | None,
    now: float,
    interval_ms: float,
    *,
    minimum_steps: int = 1,
) -> tuple[int, float]:
    """Return frames due and a clock base that preserves late-tick remainder."""
    if last_advance_at is None:
        return 1, now
    interval_s = max(0.001, interval_ms / 1000.0)
    elapsed_s = max(0.0, now - last_advance_at)
    # Subtracting two clock readings can round an exact deadline down.
    steps = max(minimum_steps, int((elapsed_s + 1e-9) / interval_s))
    return steps, min(now, last_advance_at + (steps * interval_s))


def _sample_background_color(qimg: QImage) -> tuple:
    """Sample the background color from the corners of a QImage.

    Returns the average RGB of the four corner pixels.
    """
    img = qimg.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = img.width(), img.height()
    corners = [img.pixelColor(0, 0), img.pixelColor(w - 1, 0),
               img.pixelColor(0, h - 1), img.pixelColor(w - 1, h - 1)]
    r = sum(c.red() for c in corners) // 4
    g = sum(c.green() for c in corners) // 4
    b = sum(c.blue() for c in corners) // 4
    return (r, g, b)


def _apply_chroma_key_to_image(qimg: QImage, key_rgb: tuple, threshold: int = 35) -> QImage:
    """Apply chroma-key removal to a QImage, returning an ARGB32 image with transparency."""
    import numpy as np
    img = qimg.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = img.width(), img.height()
    ptr = img.bits()
    if hasattr(ptr, "setsize"):
        ptr.setsize(h * w * 4)
    pixels = np.frombuffer(memoryview(ptr)[: h * w * 4], dtype=np.uint8).reshape((h, w, 4)).copy()

    # ARGB32 little-endian: B=0, G=1, R=2, A=3
    kr, kg, kb = key_rgb
    dr = np.abs(pixels[:, :, 2].astype(np.float32) - kr)
    dg = np.abs(pixels[:, :, 1].astype(np.float32) - kg)
    db = np.abs(pixels[:, :, 0].astype(np.float32) - kb)
    dist = np.sqrt(dr * dr + dg * dg + db * db)

    # Hard transparent
    pixels[:, :, 3][dist <= threshold] = 0

    # Soft edge falloff
    soft = threshold * 0.6
    soft_mask = (dist > threshold) & (dist <= threshold + soft)
    if np.any(soft_mask):
        fade = ((dist[soft_mask] - threshold) / soft).clip(0, 1)
        pixels[:, :, 3][soft_mask] = (255 * fade).astype(np.uint8)

    # Chroma-key compression blends the key color into antialiased subject
    # edges.  Removing alpha alone leaves a bright halo, especially around
    # pale hair.  Despill only a narrow band beside transparent pixels so
    # legitimate interior colors, such as green eyes or status icons, remain
    # unchanged.
    key_values = np.array((kr, kg, kb), dtype=np.int16)
    dominant_channel = int(np.argmax(key_values))
    other_channels = [index for index in range(3) if index != dominant_channel]
    if key_values[dominant_channel] - max(key_values[other_channels]) >= 40:
        transparent_nearby = pixels[:, :, 3] == 0
        radius = max(2, min(16, round(min(w, h) * 0.022)))
        for _ in range(radius):
            padded = np.pad(transparent_nearby, 1, constant_values=False)
            transparent_nearby = (
                transparent_nearby
                | padded[:-2, 1:-1]
                | padded[2:, 1:-1]
                | padded[1:-1, :-2]
                | padded[1:-1, 2:]
                | padded[:-2, :-2]
                | padded[:-2, 2:]
                | padded[2:, :-2]
                | padded[2:, 2:]
            )

        # Pixel storage is BGRA, while key_rgb is RGB.
        storage_channel = {0: 2, 1: 1, 2: 0}[dominant_channel]
        storage_others = [index for index in (0, 1, 2) if index != storage_channel]
        dominant_values = pixels[:, :, storage_channel]
        other_max = np.maximum(
            pixels[:, :, storage_others[0]],
            pixels[:, :, storage_others[1]],
        )
        spill = (
            (pixels[:, :, 3] > 0)
            & transparent_nearby
            & (dominant_values.astype(np.int16) - other_max.astype(np.int16) > 4)
        )
        dominant_values[spill] = other_max[spill]

    return QImage(pixels.data, w, h, w * 4, QImage.Format.Format_ARGB32).copy()


# Nose translations in source pixels for frames 19 through 63 of the
# original 1080px idle clip. Keep the head and headphones moving throughout.
_ZUCK_MUZZLE_OFFSETS = (
    (0, 1), (0, 3), (0, 6), (0, 10), (0, 15), (0, 21),
    (-1, 23), (-1, 24), (-1, 24), (-1, 24), (-1, 25), (-1, 25), (-1, 25),
    (0, 25), (2, 26), (4, 27), (7, 27), (10, 28), (13, 28), (16, 28),
    (17, 28), (18, 28), (18, 28), (18, 28), (17, 28), (15, 29), (11, 28),
    (9, 28), (6, 27), (2, 26), (1, 26), (0, 25), (-1, 25), (-1, 25),
    (-1, 25), (-2, 24), (-1, 24), (-1, 23), (0, 22), (0, 19), (0, 12),
    (0, 8), (0, 4), (0, 2), (0, 1),
)


def _idle_muzzle_filter(path: str):
    """Remove baked speech without cutting the turn out of the idle loop."""
    clip = Path(path)
    if clip.parts[-2:] != ("headphone-llama", "idle.webm"):
        return None
    try:
        with clip.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None
    if digest != "1e281705d25045b49de592dcb4a3b6ae0a965097208974f34b286d9d2c9f4c05":
        return None

    import numpy as np

    # Feather below the nose into the fur. Store only the neutral jaw, not
    # a second copy of the animation. This runs once per decode before Qt
    # scales the frame and before the audio-driven mouth is composited.
    y, x = np.mgrid[502:708, 420:678].astype(np.float32)
    x = x * (512 / 1080) - 260
    y = y * (512 / 1080) - 266
    radius = (x / 58)**2 + ((y - 15) / 49)**2
    alpha = (np.clip((1 - radius) * 2.4, 0, 1) * np.clip((y + 14) / 9, 0, 1))[:, :, None]
    rest = None

    def neutralize(index, frame):
        nonlocal rest
        if index == 0 and frame.shape[:2] == (1080, 1080):
            rest = frame[502:708, 420:678, :3].astype(np.float32)
        if rest is None or not 19 <= index < 19 + len(_ZUCK_MUZZLE_OFFSETS):
            return frame
        dx, dy = _ZUCK_MUZZLE_OFFSETS[index - 19]
        if not frame.flags.writeable:
            frame = frame.copy()
        jaw = frame[502 + dy:708 + dy, 420 + dx:678 + dx, :3]
        jaw[:] = np.rint(jaw + (rest - jaw) * alpha)
        return frame

    return neutralize


def _extract_frames_imageio(path: str, prepare_frame=None) -> Tuple[List[QImage], float]:
    """Extract frames from a WebM file using *imageio*.

    Returns ``(list_of_QImage, fps)``.
    """
    import imageio.v3 as iio
    import numpy as np

    frames: List[QImage] = []
    fps = float(iio.immeta(path, plugin="pyav").get("fps") or _DEFAULT_FPS)

    # Iterate instead of materialising the whole full-resolution video.
    neutralize = _idle_muzzle_filter(path)
    for index, frame_np in enumerate(iio.imiter(path, plugin="pyav")):
        if neutralize is not None:
            frame_np = neutralize(index, frame_np)
        frame_np = np.ascontiguousarray(frame_np)
        h, w = frame_np.shape[:2]
        channels = frame_np.shape[2] if frame_np.ndim == 3 else 1

        if channels == 4:
            fmt = QImage.Format.Format_RGBA8888
        elif channels == 3:
            fmt = QImage.Format.Format_RGB888
        else:
            fmt = QImage.Format.Format_Grayscale8

        qimg = QImage(frame_np.data, w, h, frame_np.strides[0], fmt).copy()
        prepared = prepare_frame(qimg) if prepare_frame else qimg
        if prepared is not None:
            frames.append(prepared)

    return frames, fps


def _extract_frames_cv2(path: str, prepare_frame=None) -> Tuple[List[QImage], float]:
    """Fallback frame extraction using *cv2.VideoCapture*."""
    import cv2

    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or _DEFAULT_FPS
    frames: List[QImage] = []

    neutralize = _idle_muzzle_filter(path)
    index = -1
    try:
        while True:
            ret, frame_bgr = cap.read()
            index += 1
            if not ret:
                break
            if neutralize is not None:
                frame_bgr = neutralize(index, frame_bgr)
            # BGR → RGB
            import numpy as np

            frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
            frame_rgb = np.ascontiguousarray(frame_rgb)
            h, w, ch = frame_rgb.shape
            qimg = QImage(
                frame_rgb.data, w, h, frame_rgb.strides[0], QImage.Format.Format_RGB888
            ).copy()
            prepared = prepare_frame(qimg) if prepare_frame else qimg
            if prepared is not None:
                frames.append(prepared)
    finally:
        cap.release()
    return frames, fps


# ---------------------------------------------------------------------------
# WebMPlayer
# ---------------------------------------------------------------------------

class _DecodeSignals(QObject):
    first_frame = Signal(int, QImage)
    next_frame = Signal(int, QImage)
    finished = Signal(int, object, float)


class _DecodeCancelled(Exception):
    pass


class _DecodeTask(QRunnable):
    """Decode QImages only. QPixmaps and playback stay on the GUI thread."""

    def __init__(self, generation, path, size, dpr, key, threshold):
        super().__init__()
        self.setAutoDelete(False)
        self.signals = _DecodeSignals()
        self.cancelled = Event()
        self.generation, self.path = generation, path
        self.size, self.dpr, self.key, self.threshold = size, dpr, key, threshold

    def run(self):
        first = True
        effective_key = self.key

        def _safe_emit(sig, *args):
            if self.cancelled.is_set():
                return
            try:
                sig.emit(*args)
            except RuntimeError:
                # Signal source (QObject) was destroyed while background decode was in flight.
                self.cancelled.set()

        def prepare(image):
            nonlocal first, effective_key
            if self.cancelled.is_set():
                raise _DecodeCancelled()
            if first and self.key is not None:
                effective_key = _sample_background_color(image)
            if effective_key is not None:
                image = _apply_chroma_key_to_image(image, effective_key, self.threshold)
                image = clear_avatar_matte(image, self.path)
            if self.size is not None:
                image = image.scaled(
                    QSize(max(1, int(self.size.width() * self.dpr)),
                          max(1, int(self.size.height() * self.dpr))),
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
            if first:
                _safe_emit(self.signals.first_frame, self.generation, image)
                first = False
            else:
                _safe_emit(self.signals.next_frame, self.generation, image)
            if self.cancelled.is_set():
                raise _DecodeCancelled()
            # Already handed off to Qt. Retaining each QImage until the
            # completion event duplicates the entire Retina clip in memory.
            return None

        try:
            if self.cancelled.is_set():
                return
            try:
                images, fps = _extract_frames_imageio(self.path, prepare_frame=prepare)
            except _DecodeCancelled:
                return
            except Exception:
                first, effective_key = True, self.key
                images, fps = _extract_frames_cv2(self.path, prepare_frame=prepare)
            if not self.cancelled.is_set():
                _safe_emit(self.signals.finished, self.generation, images, fps)
        except _DecodeCancelled:
            pass
        except Exception:
            if not self.cancelled.is_set():
                _safe_emit(self.signals.finished, self.generation, [], _DEFAULT_FPS)


# Serial decoding bounds transient video memory. Foreground loads take priority
# over queued preloads without ever blocking the Qt event loop.
_decode_pool = None


class WebMPlayer(QObject):
    """Plays WebM animations with ping-pong looping via frame extraction."""

    frame_ready = Signal(QPixmap)
    loaded = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._frames: List[QPixmap] = []
        self._source_images: List[QImage] = []
        self._current_index: int = 0
        self._forward: bool = True
        self._pingpong: bool = True
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._advance)
        self._source_interval_ms = 1000.0 / _DEFAULT_FPS
        self._last_advance_at: float | None = None
        self._size: QSize | None = None
        self._device_pixel_ratio: float = 1.0
        self._decode_generation = 0
        self._decode_task = None
        self._play_requested = False
        self._frame_stepper = None
        self._settle = None

    def set_frame_stepper(self, stepper) -> None:
        """Install an optional ``(current_index, num_frames, steps) -> next_index`` callback."""
        self._frame_stepper = stepper

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def memory_bytes(self) -> int:
        """Decoded pixel storage, including physical pixels on Retina screens."""
        return sum(frame.width() * frame.height() * frame.depth() // 8
                   for frame in self._frames)

    def release_frames(self) -> None:
        """Release evicted pixels now rather than waiting for Qt's event loop."""
        self.stop()
        self._cancel_decode()
        self._frames = []
        self._source_images = []

    def _cancel_decode(self):
        self._decode_generation += 1
        if self._decode_task is not None:
            self._decode_task.cancelled.set()
            self._decode_task = None

    def _set_source_fps(self, fps: float) -> None:
        if not isfinite(fps) or fps <= 0:
            fps = _DEFAULT_FPS
        self._source_interval_ms = 1000.0 / fps
        self._schedule_next_frame()

    def load_async(self, webm_path, playback="pingpong", chroma_key=None,
                   chroma_threshold=35, *, priority=1):
        """Show the first decoded frame without waiting for the whole clip."""
        global _decode_pool
        self.release_frames()
        self._set_source_fps(_DEFAULT_FPS)
        self._current_index, self._forward = 0, True
        self._pingpong = playback == "pingpong"
        task = _DecodeTask(self._decode_generation, webm_path, self._size,
                           self._device_pixel_ratio, chroma_key, chroma_threshold)
        task.signals.first_frame.connect(self._on_decoded_first_frame)
        task.signals.next_frame.connect(self._on_decoded_next_frame)
        task.signals.finished.connect(self._on_decoded_frames)
        self._decode_task = task
        if _decode_pool is None:
            _decode_pool = QThreadPool()
            _decode_pool.setMaxThreadCount(1)
        _decode_pool.start(task, priority)

    def _on_decoded_first_frame(self, generation, image):
        if generation != self._decode_generation:
            return
        self._source_images = [image]
        self._rebuild_frames()
        if self._play_requested:
            self.play()

    def _on_decoded_next_frame(self, generation, image):
        if generation == self._decode_generation:
            self._frames.append(self._display_frame(image))

    def _on_decoded_frames(self, generation, images, fps):
        if generation != self._decode_generation:
            return
        self._decode_task = None
        # Frames have already been delivered in order on the GUI thread.
        # Do not rebuild the entire clip here and stall its playback again.
        self._set_source_fps(fps)
        self.loaded.emit()

    def load(self, webm_path: str, playback: str = "pingpong",
             chroma_key: tuple | None = None, chroma_threshold: int = 35) -> None:
        """Extract all frames from *webm_path* and prepare for playback.

        If *chroma_key* is provided (RGB tuple), applies chroma-key removal
        during frame extraction so the resulting pixmaps have transparency.
        """
        self.stop()
        self._cancel_decode()
        self._frames = []
        self._source_images = []
        self._current_index = 0
        self._forward = True
        self._pingpong = (playback == "pingpong")

        qimages: List[QImage] = []
        fps = _DEFAULT_FPS
        effective_key = chroma_key
        first_frame = True

        def prepare_frame(image):
            nonlocal effective_key, first_frame
            if first_frame and chroma_key is not None:
                effective_key = _sample_background_color(image)
            first_frame = False
            if effective_key is not None:
                image = _apply_chroma_key_to_image(image, effective_key, chroma_threshold)
                image = clear_avatar_matte(image, webm_path)
            if self._size is not None:
                image = image.scaled(
                    QSize(max(1, int(self._size.width() * self._device_pixel_ratio)),
                          max(1, int(self._size.height() * self._device_pixel_ratio))),
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
            return image

        try:
            qimages, fps = _extract_frames_imageio(webm_path, prepare_frame=prepare_frame)
        except Exception:
            try:
                first_frame = True
                effective_key = chroma_key
                qimages, fps = _extract_frames_cv2(webm_path, prepare_frame=prepare_frame)
            except Exception:
                return

        if not qimages:
            return

        self._source_images = qimages
        self._rebuild_frames()

        self._set_source_fps(fps)

    def play(self) -> None:
        """Start the ping-pong playback loop."""
        self._play_requested = True
        if not self._frames:
            return
        # Emit the first frame immediately
        self._last_advance_at = time.monotonic()
        self._schedule_next_frame()
        self.frame_ready.emit(self._frames[self._current_index])

    def settle_to_rest(self, finished) -> bool:
        """Follow a gesture to its nearest neutral endpoint in at most 12 ticks."""
        if self._decode_task is not None or not self._play_requested or not self._frames:
            return False
        last = len(self._frames) - 1
        target = 0 if self._current_index <= last // 2 else last
        distance = abs(target - self._current_index)
        if distance < 2:
            return False
        self._settle = (target, ceil(distance / 12), finished)
        return True

    def stop(self) -> None:
        """Stop playback."""
        self._settle = None
        self._play_requested = False
        self._timer.stop()
        self._last_advance_at = None

    def set_size(self, width: int, height: int) -> None:
        """Set the display size. Rescales existing frames if loaded."""
        self._size = QSize(width, height)
        if self._source_images or self._frames:
            self._rebuild_frames()

    def set_device_pixel_ratio(self, dpr: float) -> None:
        """Set DPR so frames are rendered at physical pixel density."""
        safe_dpr = max(1.0, float(dpr or 1.0))
        if abs(safe_dpr - self._device_pixel_ratio) < 0.001:
            return
        self._device_pixel_ratio = safe_dpr
        if self._source_images or self._frames:
            self._rebuild_frames()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _schedule_next_frame(self) -> None:
        if self._last_advance_at is None:
            return
        # Schedule from the source clock to avoid rounding every frame's
        # duration up independently, especially at fractional frame rates.
        remaining_ms = self._source_interval_ms - (time.monotonic() - self._last_advance_at) * 1000
        self._timer.start(max(1, ceil(remaining_ms)))

    def _advance(self) -> None:
        """Advance to the next frame using pingpong or loop logic."""
        if not self._frames or self._last_advance_at is None:
            return
        steps, self._last_advance_at = elapsed_frame_steps(
            self._last_advance_at, time.monotonic(), self._source_interval_ms, minimum_steps=0
        )
        self._schedule_next_frame()
        if not steps:
            return
        if self._settle is not None:
            target, stride, finished = self._settle
            delta = target - self._current_index
            self._current_index += max(-stride * steps, min(delta, stride * steps))
            self.frame_ready.emit(self._frames[self._current_index])
            if self._settle is not None and self._current_index == target:
                self.stop()
                finished()
            return
        if self._decode_task is not None:
            # The end of the available buffer is not the end of the clip.
            # Wait there for more frames instead of reversing or looping early.
            self._current_index = min(self._current_index + steps, len(self._frames) - 1)
        elif self._frame_stepper is not None:
            self._current_index = int(
                self._frame_stepper(self._current_index, len(self._frames), steps)
            ) % len(self._frames)
        elif self._pingpong:
            steps %= max(1, 2 * (len(self._frames) - 1))
            for _ in range(steps):
                self._current_index, self._forward = advance_pingpong(
                    self._current_index, len(self._frames), self._forward
                )
        else:
            self._current_index = (self._current_index + steps) % len(self._frames)
        self.frame_ready.emit(self._frames[self._current_index])

    def _rebuild_frames(self) -> None:
        """Rebuild display frames from original decoded images."""
        # The decoded source video can be hundreds of megabytes even for a
        # tiny 80px oracle.  Use existing pixmaps as resize sources after the
        # initial build, then release decoded QImages instead of retaining two
        # full frame sets for the lifetime of the app.
        source_images = self._source_images or [px.toImage() for px in self._frames]
        self._frames = [self._display_frame(image) for image in source_images]
        self._source_images = []
        if self._frames:
            self._current_index = max(0, min(self._current_index, len(self._frames) - 1))

    def _display_frame(self, image):
        dpr = max(1.0, float(self._device_pixel_ratio or 1.0))
        if self._size is not None:
            image = image.scaled(
                QSize(max(1, int(self._size.width() * dpr)),
                      max(1, int(self._size.height() * dpr))),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(dpr)
        return pixmap
