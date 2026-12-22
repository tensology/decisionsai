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


def _splash_confirmation_icon_path() -> str | None:
    root = Path(__file__).resolve().parents[3]
    for rel in (
        "assets/images/icon.png",
        "assets/images/decisions_icon.png",
        "assets/images/logo.png",
        "assets/images/avatar.webp",
    ):
        cand = root / rel
        if cand.is_file():
            return str(cand)
    return None


def _disable_splash_video_in_settings() -> bool:
    """Persist ``show_splash_video = False`` in the DecisionsAI settings database."""
    try:
        from distr.core.settings import load_settings_from_db, save_settings_to_db

        settings = load_settings_from_db() or {}
        settings["show_splash_video"] = False
        save_settings_to_db(settings)
        logger.info("Disabled startup splash video in settings after user skipped intro.")
        return True
    except Exception as exc:
        logger.warning("Failed to save show_splash_video=False: %s", exc)
        return False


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
        self._confirming = False
        self._started = False
        self._close_btn = None
        self._hover_timer = None
        self._hold_timer = None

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
        self._setup_hover_close_button()
        QtCore.QTimer.singleShot(1200, self._show_if_pending)

    def _setup_hover_close_button(self) -> None:
        """Create a floating top-right black circle with white X, shown only on top-right hover."""
        btn = QtWidgets.QPushButton("×", None)
        btn.setObjectName("startupSplashCloseBtn")
        btn.setWindowFlags(
            QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
            | QtCore.Qt.WindowType.Tool
        )
        btn.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
        btn.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        btn.setFixedSize(32, 32)
        btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        btn.setToolTip("Close intro")
        btn.setStyleSheet(
            """
            QPushButton#startupSplashCloseBtn {
                background-color: rgba(0, 0, 0, 215);
                color: #ffffff;
                border: 1.5px solid rgba(255, 255, 255, 200);
                border-radius: 16px;
                font-size: 20px;
                font-weight: 700;
                padding: 0px 0px 2px 0px;
            }
            QPushButton#startupSplashCloseBtn:hover {
                background-color: rgba(20, 20, 24, 245);
                border: 1.5px solid #ffffff;
            }
            """
        )
        btn.clicked.connect(self._on_close_button_clicked)
        btn.hide()
        self._close_btn = btn

        self._hover_timer = QtCore.QTimer(self)
        self._hover_timer.setInterval(60)
        self._hover_timer.timeout.connect(self._update_hover_close_visibility)
        self._hover_timer.start()

    def _position_close_button(self) -> None:
        btn = getattr(self, "_close_btn", None)
        if btn is None:
            return
        top_left = self.mapToGlobal(QtCore.QPoint(0, 0))
        btn.move(top_left.x() + max(0, self.width() - btn.width() - 12), top_left.y() + 12)

    def _is_cursor_in_top_right_hotzone(self, global_pos: QtCore.QPoint) -> bool:
        if not self.isVisible() or self._closing:
            return False
        local = self.mapFromGlobal(global_pos)
        w = max(1, self.width())
        h = max(1, self.height())
        hot_w = min(110, w // 3)
        hot_h = min(100, h // 3)
        return (w - hot_w) <= local.x() <= w and 0 <= local.y() <= hot_h

    def _update_hover_close_visibility(self) -> None:
        btn = getattr(self, "_close_btn", None)
        if btn is None:
            return
        if self._closing or not self.isVisible():
            if btn.isVisible():
                btn.hide()
            return
        in_zone = self._is_cursor_in_top_right_hotzone(QtGui.QCursor.pos())
        if in_zone:
            self._position_close_button()
            if not btn.isVisible():
                btn.show()
            btn.raise_()
        elif btn.isVisible():
            btn.hide()

    def _refresh_audio_hold(self) -> None:
        """Keep the cross-process startup-audio hold alive while the splash video is still playing."""
        if self._closing or getattr(self, "_closed", False):
            return
        try:
            from distr.core.about_audio import mark_about_audio_started

            remaining_s = _SPLASH_SECONDS
            if self._player is not None:
                dur_ms = int(self._player.duration() or 0)
                pos_ms = int(self._player.position() or 0)
                if dur_ms > 0:
                    remaining_s = max(2.5, ((dur_ms - pos_ms) / 1000.0) + 1.0)
            mark_about_audio_started(remaining_s)
        except Exception:
            pass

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
            # Hold TTS while the entire stitched intro video plays, refreshing on a heartbeat.
            self._refresh_audio_hold()
            if self._hold_timer is None:
                self._hold_timer = QtCore.QTimer(self)
                self._hold_timer.setInterval(1000)
                self._hold_timer.timeout.connect(self._refresh_audio_hold)
                self._hold_timer.start()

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

    def _prompt_play_next_time(self) -> bool:
        """Ask whether to keep playing the intro video on future startups (same native dialog style as Quit)."""
        msg = QtWidgets.QMessageBox(None)
        msg.setWindowTitle("Startup Intro")
        msg.setText("Play this intro video next time DecisionsAI starts?")
        msg.setIcon(QtWidgets.QMessageBox.Icon.NoIcon)
        icon_path = _splash_confirmation_icon_path()
        if icon_path:
            pm = QtGui.QPixmap(icon_path)
            if not pm.isNull():
                scaled = pm.scaled(
                    48,
                    48,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
                msg.setIconPixmap(scaled)
                msg.setWindowIcon(QtGui.QIcon(pm))
        msg.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No
        )
        msg.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Yes)
        msg.setWindowModality(QtCore.Qt.WindowModality.ApplicationModal)
        msg.setWindowFlag(QtCore.Qt.WindowType.WindowStaysOnTopHint, True)
        reply = msg.exec()
        return reply != QtWidgets.QMessageBox.StandardButton.No

    def _on_close_button_clicked(self) -> None:
        """Stop the splash immediately, ask whether to play next time, save if No, then finish."""
        if self._closing or self._confirming:
            return
        self._confirming = True
        if self._hover_timer is not None:
            self._hover_timer.stop()
        if self._hold_timer is not None:
            self._hold_timer.stop()
        if self._close_btn is not None:
            self._close_btn.hide()
        try:
            if self._player is not None:
                self._player.stop()
        except Exception:
            pass
        self.hide()
        try:
            play_next_time = self._prompt_play_next_time()
            if not play_next_time:
                _disable_splash_video_in_settings()
        finally:
            self._confirming = False
            self._closing = True
            self._close_now()

    def _finish(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._hover_timer is not None:
            self._hover_timer.stop()
        if self._hold_timer is not None:
            self._hold_timer.stop()
        if self._close_btn is not None:
            self._close_btn.hide()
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
        if self._hover_timer is not None:
            self._hover_timer.stop()
        if self._hold_timer is not None:
            self._hold_timer.stop()
        if self._close_btn is not None:
            try:
                self._close_btn.hide()
                self._close_btn.close()
            except Exception:
                pass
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
    QtCore.QTimer.singleShot(
        45000,
        lambda: None if getattr(splash, "_confirming", False) else app.quit(),
    )  # hard ceiling for stitched intro clip (never kills open confirmation dialog)
    return app.exec()


if __name__ == "__main__":
    import sys as _sys

    raise SystemExit(run_standalone(_sys.argv[1] if len(_sys.argv) > 1 else None))
