"""Startup splash: plays the Tensology intro video in its own process.

Runs standalone (launched by the app) so startup work cannot freeze it. The clip is
preloaded into memory; the window shows and playback starts only when the decoder is
ready.

Playback uses the native ``QVideoWidget`` — on this machine the Qt-scene render path
falls back to CPU and glitches. Corners are rounded by masking the top-level window
(a native video surface ignores masks on the widget itself).

No padding, no title — just the clip in a rounded white border.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets

logger = logging.getLogger(__name__)

_VIDEO_RELATIVE = "assets/video/tensology-intro.mp4"
_VIDEO_WIDTH = 720
_VIDEO_HEIGHT = 405
_BORDER = 3
_CARD_RADIUS = 18
_SPLASH_SECONDS = 20.5  # stitched Tensology + DecisionsAI intro clip length; holds TTS while video plays


def _video_path() -> str:
    # distr/gui/dialogs/startup_splash.py -> project root
    root = Path(__file__).resolve().parents[3]
    return str(root / _VIDEO_RELATIVE)


class StartupSplash(QtWidgets.QWidget):
    finished = QtCore.pyqtSignal()

    def __init__(self, message: str = "", video_path: str | None = None):
        super().__init__(
            None,
            QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setObjectName("startupSplash")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._player = None
        self._audio = None
        self._video = None
        self._buffer = None  # keeps the in-memory clip alive
        self._fallback = None
        self._closing = False
        self._started = False

        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self._card = QtWidgets.QWidget(self)
        self._card.setObjectName("startupSplashCard")
        outer.addWidget(self._card)

        card = QtWidgets.QVBoxLayout(self._card)
        card.setContentsMargins(0, 0, 0, 0)
        card.setSpacing(0)
        self._card_layout = card

        self._card.setStyleSheet(
            f"""
            QWidget#startupSplashCard {{
                background-color: transparent;
                border: {_BORDER}px solid #ffffff;
                border-radius: {_CARD_RADIUS}px;
            }}
            QLabel#startupSplashFallback {{
                color: #ffffff;
                font-size: 14px;
                background: transparent;
                padding: 60px 40px;
            }}
            """
        )

        self._start_video(video_path or _video_path())
        QtCore.QTimer.singleShot(1200, self._show_if_pending)

    # ── video ───────────────────────────────────────────────────────────────

    def _start_video(self, path: str) -> None:
        source = Path(path)
        if not source.is_file():
            self._show_fallback("Starting Decisions…")
            return
        try:
            from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
            from PyQt6.QtMultimediaWidgets import QVideoWidget

            self._video = QVideoWidget(self._card)
            self._video.setFixedSize(_VIDEO_WIDTH, _VIDEO_HEIGHT)
            self._video.setStyleSheet("background: black;")
            self._card_layout.addWidget(self._video)

            # Preload the whole clip into memory so playback never waits on disk.
            self._buffer = QtCore.QBuffer(self)
            self._buffer.setData(source.read_bytes())
            self._buffer.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)

            self._player = QMediaPlayer(self)
            self._audio = QAudioOutput(self)
            self._audio.setVolume(1.0)
            self._player.setAudioOutput(self._audio)
            self._player.setVideoOutput(self._video)
            self._player.mediaStatusChanged.connect(self._on_status)
            self._player.errorOccurred.connect(lambda *_: self._show_fallback("Starting Decisions…"))
            self._player.setSourceDevice(self._buffer)
            self._apply_window_mask()
        except Exception as exc:  # multimedia missing or broken — never block boot
            logger.warning("Startup video unavailable: %s", exc)
            self._show_fallback("Starting Decisions…")

    def _show_if_pending(self) -> None:
        if self._started or self._closing:
            return
        self._present()

    def _present(self) -> None:
        if self._closing:
            return
        if not self.isVisible():
            self.adjustSize()
            self._apply_window_mask()
            screen = QtWidgets.QApplication.primaryScreen()
            if screen:
                geo = screen.availableGeometry()
                self.move(
                    geo.center().x() - self.width() // 2,
                    geo.center().y() - self.height() // 2,
                )
            self.show()
        self.raise_()
        if not self._started and self._player is not None:
            self._started = True
            self._player.play()
            # Hold TTS while the intro video's audio plays.
            try:
                from distr.core.about_audio import mark_about_audio_started

                dur_ms = int(self._player.duration() or 0)
                hold_s = max(_SPLASH_SECONDS, (dur_ms / 1000.0) + 0.5) if dur_ms > 0 else _SPLASH_SECONDS
                mark_about_audio_started(hold_s)
            except Exception:
                pass

    def _apply_window_mask(self) -> None:
        """Round the whole window so the native video surface is clipped too."""
        size = self.size()
        if size.width() <= 0 or size.height() <= 0:
            return
        path = QtGui.QPainterPath()
        path.addRoundedRect(
            QtCore.QRectF(0, 0, size.width(), size.height()),
            _CARD_RADIUS,
            _CARD_RADIUS,
        )
        self.setMask(QtGui.QRegion(path.toFillPolygon().toPolygon()))

    def resizeEvent(self, event):  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self._apply_window_mask()

    def _on_status(self, status) -> None:
        from PyQt6.QtMultimedia import QMediaPlayer

        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._present()
        elif status in (
            QMediaPlayer.MediaStatus.EndOfMedia,
            QMediaPlayer.MediaStatus.InvalidMedia,
        ):
            self._finish()

    def _show_fallback(self, message: str) -> None:
        if self._video is not None:
            self._video.setVisible(False)
        if self._fallback is None:
            self._fallback = QtWidgets.QLabel(message, self._card)
            self._fallback.setObjectName("startupSplashFallback")
            self._fallback.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            self._card_layout.addWidget(self._fallback)
        else:
            self._fallback.setText(message)
        self._fallback.setVisible(True)
        self._present()

    def _finish(self) -> None:
        if self._closing:
            return
        self._closing = True
        # Fade out instead of vanishing — an abrupt close flashes a black frame.
        self._fade = QtCore.QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(220)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self._close_now)
        self._fade.start(QtCore.QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
        # Safety: if the animation is unavailable, close anyway.
        QtCore.QTimer.singleShot(500, self._close_now)

    def _close_now(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self.hide()
        try:
            if self._player is not None:
                self._player.stop()
        except Exception:
            pass
        try:
            from distr.core.about_audio import clear_about_audio

            clear_about_audio()
        except Exception:
            pass
        self.close()
        self.finished.emit()


def show_startup_splash(message: str = "", video_path: str | None = None) -> StartupSplash:
    return StartupSplash(message=message, video_path=video_path)


def run_standalone(video_path: str | None = None) -> int:
    """Play the splash in its own process so startup work cannot freeze it."""
    import sys

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    splash = StartupSplash(video_path=video_path)
    splash.finished.connect(app.quit)
    QtCore.QTimer.singleShot(45000, app.quit)  # hard ceiling for stitched intro clip
    return app.exec()


if __name__ == "__main__":
    import sys as _sys

    raise SystemExit(run_standalone(_sys.argv[1] if len(_sys.argv) > 1 else None))
