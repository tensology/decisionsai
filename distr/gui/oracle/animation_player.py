"""AnimationPlayer — unified animation player for GIF and WebM formats.

Detects format from file extension and delegates to GifPlayer (QMovie wrapper)
for .gif files or WebMPlayer (frame extraction + ping-pong) for .webm files.

Requirements: 3.5, 4.3, 5.2
"""

from __future__ import annotations

import os
from collections import OrderedDict

import time

from PySide6.QtCore import QObject, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QPixmap, QMovie


# ---------------------------------------------------------------------------
# GifPlayer — wraps QMovie for GIF playback
# ---------------------------------------------------------------------------


class GifPlayer(QObject):
    """Plays GIF animations with ping-pong looping via frame extraction.

    Extracts all frames from the GIF using QMovie, stores them as QPixmap
    objects, then uses a QTimer to drive ping-pong playback (forward then
    backward, repeating).
    """

    frame_ready = Signal(QPixmap)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._frames: list[QPixmap] = []
        self._current_index: int = 0
        self._forward: bool = True
        self._pingpong: bool = True  # default to pingpong, can be set to False for loop
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._advance)
        self._interval_ms: int = 66  # cap tiny tray animation work at ~15 fps
        self._last_advance_at: float | None = None
        self._size: QSize | None = None

    def load(self, file_path: str, playback: str = "pingpong") -> None:
        """Extract all frames from a GIF file for playback."""
        self.stop()
        self._frames = []
        self._current_index = 0
        self._forward = True
        self._pingpong = (playback == "pingpong")

        movie = QMovie(file_path)
        if not movie.isValid():
            return

        # Extract every frame from the GIF
        movie.jumpToFrame(0)
        frame_count = movie.frameCount()
        if frame_count <= 0:
            # frameCount() can return -1 for some GIFs — iterate until we loop
            frame_count = 1000  # safety cap

        seen_first = None
        for i in range(frame_count):
            pixmap = movie.currentPixmap()
            if pixmap.isNull():
                break

            # Detect loop: if we've seen the first frame's data again, stop
            if i == 0:
                seen_first = pixmap.toImage()
            elif i > 0 and movie.frameCount() <= 0:
                # Only do loop detection when frameCount is unknown
                img = pixmap.toImage()
                if img == seen_first:
                    break

            self._frames.append(pixmap)

            # Get frame delay for timing (use first frame's delay)
            if i == 0:
                delay = movie.nextFrameDelay()
                if delay > 0:
                    self._interval_ms = max(66, delay)

            if not movie.jumpToNextFrame():
                break

        movie.stop()

    def play(self) -> None:
        if not self._frames:
            return
        self.frame_ready.emit(self._frames[self._current_index])
        self._last_advance_at = time.monotonic()
        self._timer.start(self._interval_ms)

    def stop(self) -> None:
        self._timer.stop()
        self._last_advance_at = None

    def set_size(self, width: int, height: int) -> None:
        self._size = QSize(width, height)

    def _advance(self) -> None:
        """Advance to the next frame using pingpong or loop logic."""
        if not self._frames:
            return
        now = time.monotonic()
        from distr.gui.oracle.webm_player import elapsed_frame_steps
        steps, self._last_advance_at = elapsed_frame_steps(
            self._last_advance_at, now, self._interval_ms
        )
        if self._pingpong:
            from distr.gui.oracle.webm_player import advance_pingpong
            # Skip frames after an event-loop stall instead of playing the
            # animation in slow motion while it catches up.
            steps %= max(1, 2 * (len(self._frames) - 1))
            for _ in range(steps):
                self._current_index, self._forward = advance_pingpong(
                    self._current_index, len(self._frames), self._forward
                )
        else:
            self._current_index = (self._current_index + steps) % len(self._frames)
        self.frame_ready.emit(self._frames[self._current_index])


# ---------------------------------------------------------------------------
# AnimationPlayer — format-detecting facade
# ---------------------------------------------------------------------------


class AnimationPlayer(QObject):
    """Unified animation player that handles both GIF and WebM formats.

    Detects format from file extension and delegates to the appropriate
    internal player.  Emits ``frame_ready`` with each new QPixmap frame.
    """

    frame_ready = Signal(QPixmap)
    clip_loaded = Signal(str, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._player: GifPlayer | None = None
        self._webm_player = None  # WebMPlayer, imported lazily
        self._frame_stepper = None
        self._width: int = 0
        self._height: int = 0
        self._device_pixel_ratio: float = 1.0
        # Keep a small LRU of decoded WebM players. Avatar state changes used
        # to decode every frame again on the GUI thread, adding about one
        # second between a shortcut press and its visual response.
        self._webm_cache = OrderedDict()
        self._webm_cache_limit = 8
        # A count alone can retain hundreds of MiB at large/Retina sizes.
        # Keep the active animation even if it alone exceeds this budget.
        self._webm_cache_bytes_limit = 64 * 1024 * 1024

    def _webm_cache_key(
        self,
        file_path: str,
        playback: str,
        chroma_key: tuple | None,
        chroma_threshold: int,
    ) -> tuple:
        try:
            modified_ns = os.stat(file_path).st_mtime_ns
        except OSError:
            modified_ns = 0
        return (
            os.path.abspath(file_path),
            modified_ns,
            playback,
            tuple(chroma_key) if chroma_key is not None else None,
            int(chroma_threshold),
            self._width,
            self._height,
            round(self._device_pixel_ratio, 3),
        )

    def _trim_webm_cache(self) -> None:
        total = sum(int(player.memory_bytes) for player in self._webm_cache.values())
        for key, player in list(self._webm_cache.items()):
            if (len(self._webm_cache) <= self._webm_cache_limit
                    and total <= self._webm_cache_bytes_limit):
                break
            if player is self._webm_player:
                continue
            del self._webm_cache[key]
            total -= int(player.memory_bytes)
            player.release_frames()
            player.deleteLater()

    def load(self, file_path: str, playback: str = "loop",
             chroma_key: tuple | None = None, chroma_threshold: int = 35) -> None:
        """Detect format from extension and create the appropriate player."""
        self.stop()
        # Preempt unfinished preloads/previous states so the pressed shortcut
        # is next in the serial decoder queue, rather than waiting for a clip.
        requested_key = self._webm_cache_key(file_path, playback, chroma_key, chroma_threshold)
        for key, cached in list(self._webm_cache.items()):
            if key != requested_key and cached._decode_task is not None:
                del self._webm_cache[key]
                cached.release_frames()
                cached.deleteLater()

        if file_path.lower().endswith(".gif"):
            player = GifPlayer(self)
            player.frame_ready.connect(self.frame_ready)
            player.load(file_path, playback=playback)
            if self._width and self._height:
                player.set_size(self._width, self._height)
            self._player = player
            self._webm_player = None
        elif file_path.lower().endswith(".webm"):
            from distr.gui.oracle.webm_player import WebMPlayer
            cache_key = self._webm_cache_key(
                file_path, playback, chroma_key, chroma_threshold
            )
            player = self._webm_cache.pop(cache_key, None)
            if player is None:
                player = WebMPlayer(self)
                player.frame_ready.connect(self.frame_ready)
                player.loaded.connect(self._trim_webm_cache)
                player.loaded.connect(
                    lambda p=file_path, pl=player: self.clip_loaded.emit(p, pl._frames)
                )
                player.set_frame_stepper(self._frame_stepper)
                player.set_device_pixel_ratio(self._device_pixel_ratio)
                # Size before load so the first frame build never creates a
                # second full-resolution QPixmap set only to shrink it again.
                if self._width and self._height:
                    player.set_size(self._width, self._height)
                player.load_async(file_path, playback=playback,
                                  chroma_key=chroma_key, chroma_threshold=chroma_threshold)
            else:
                player.set_frame_stepper(self._frame_stepper)
                if player._decode_task is None and player._frames:
                    self.clip_loaded.emit(file_path, player._frames)
            self._webm_cache[cache_key] = player
            self._webm_player = player
            self._trim_webm_cache()
            self._player = None
        elif file_path.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            # Static image — emit a single frame
            pixmap = QPixmap(file_path)
            if file_path.lower().endswith(".webp") and not pixmap.isNull():
                from distr.gui.oracle.avatar_matte import clear_avatar_matte
                pixmap = QPixmap.fromImage(clear_avatar_matte(pixmap.toImage(), file_path))
            if not pixmap.isNull():
                self.frame_ready.emit(pixmap)
            self._player = None
            self._webm_player = None

    def set_frame_stepper(self, stepper) -> None:
        """Install an optional frame-pacing callback for WebM playback."""
        self._frame_stepper = stepper
        if self._webm_player is not None:
            self._webm_player.set_frame_stepper(stepper)

    def preload(self, file_path: str, playback: str = "loop",
                chroma_key: tuple | None = None,
                chroma_threshold: int = 35) -> None:
        """Decode a WebM into the LRU without changing the active animation."""
        # The active clip cannot be evicted. Decoding a second clip just to
        # discard it on completion can stall blinking and speech on Retina.
        if (self._webm_player is not None
                and self._webm_player.memory_bytes >= self._webm_cache_bytes_limit):
            return
        if not file_path.lower().endswith(".webm"):
            return
        cache_key = self._webm_cache_key(
            file_path, playback, chroma_key, chroma_threshold
        )
        if cache_key in self._webm_cache:
            self._webm_cache.move_to_end(cache_key)
            return

        from distr.gui.oracle.webm_player import WebMPlayer

        player = WebMPlayer(self)
        player.frame_ready.connect(self.frame_ready)
        player.loaded.connect(self._trim_webm_cache)
        player.set_device_pixel_ratio(self._device_pixel_ratio)
        if self._width and self._height:
            player.set_size(self._width, self._height)
        player.load_async(
            file_path,
            playback=playback,
            chroma_key=chroma_key,
            chroma_threshold=chroma_threshold,
            priority=0,
        )
        self._webm_cache[cache_key] = player
        self._trim_webm_cache()

    def play(self) -> None:
        """Start playback on the active player."""
        if self._player is not None:
            self._player.play()
        if self._webm_player is not None:
            self._webm_player.play()

    def stop(self) -> None:
        """Stop playback on the active player."""
        if self._player is not None:
            self._player.stop()
            self._player = None
        if self._webm_player is not None:
            self._webm_player.stop()
            self._webm_player = None

    def set_size(self, width: int, height: int) -> None:
        """Set the display size for the active player."""
        if (width, height) == (self._width, self._height):
            return
        self._width = width
        self._height = height
        if self._player is not None:
            self._player.set_size(width, height)
        if self._webm_player is not None:
            self._webm_player.set_size(width, height)
        self._trim_webm_cache()

    def set_device_pixel_ratio(self, dpr: float) -> None:
        """Set device pixel ratio used by WebM playback frames."""
        safe_dpr = max(1.0, float(dpr or 1.0))
        if abs(safe_dpr - self._device_pixel_ratio) < 0.001:
            return
        self._device_pixel_ratio = safe_dpr
        if self._webm_player is not None:
            self._webm_player.set_device_pixel_ratio(self._device_pixel_ratio)
        self._trim_webm_cache()
