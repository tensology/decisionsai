from distr.core.appearance_defaults import DEFAULT_PLAYER_LOCKED, DEFAULT_PLAYER_PROPORTION
from distr.core.paths import ICONS_DIR
from distr.core.signals import signal_manager
from distr.gui.voice_wave import VoiceWaveDisplay
from PySide6 import QtWidgets, QtCore, QtGui
from PySide6.QtCore import Qt, QSize, QTimer, QPropertyAnimation, QEasingCurve
import logging
import os
import threading

# Design size of the pill at the reference avatar size. Everything inside is
# expressed in these units and scaled by set_ui_scale(), which the Oracle drives
# from its own on-screen size so the player stays in proportion with the avatar.
BASE_WIDTH = 300
BASE_HEIGHT = 60
BASE_RADIUS = 30
REFERENCE_AVATAR_PX = 180
# Default pill width as a multiple of the avatar width. The user can change this
# and lock it, so the pill scales with the avatar at the proportion they chose.
DEFAULT_PROPORTION = DEFAULT_PLAYER_PROPORTION
# Absolute bounds so a small avatar still gets a legible pill and a huge one
# does not get an absurd slab.
MIN_PILL_PX = 180
MAX_PILL_PX = 760
MIN_UI_SCALE = 0.40
MAX_UI_SCALE = 2.60

def pill_width_for_avatar(
    avatar_px: float,
    proportion: float = DEFAULT_PROPORTION,
    locked: bool = DEFAULT_PLAYER_LOCKED,
    fixed_px: int = 0,
) -> int:
    """Pill width in pixels for an avatar of ``avatar_px``.

    Locked: width tracks the avatar at the stored proportion, so resizing the
    avatar resizes the pill while keeping the look the user chose.
    Unlocked: the width is the absolute size the user set, and avatar resizes
    leave the pill alone.
    """
    fixed = int(fixed_px or 0)
    if not locked and fixed > 0:
        width = fixed
    else:
        width = int(round(float(avatar_px) * float(proportion or DEFAULT_PROPORTION)))
    return int(max(MIN_PILL_PX, min(MAX_PILL_PX, width)))


def pill_scale_for_width(width_px: float) -> float:
    return max(MIN_UI_SCALE, min(MAX_UI_SCALE, float(width_px) / float(BASE_WIDTH)))


def pill_scale_for_avatar(avatar_px: float, proportion: float = DEFAULT_PROPORTION,
                          locked: bool = DEFAULT_PLAYER_LOCKED, fixed_px: int = 0) -> float:
    """Convenience wrapper: avatar size in, UI scale out."""
    width = pill_width_for_avatar(avatar_px, proportion, locked, fixed_px)
    return pill_scale_for_width(width)


class PlayerWindow(QtWidgets.QWidget):
    """
    PlayerWindow: Always-on-top floating window for voice activity and controls.
    Formerly VoiceBoxWindow.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        
        self.oracle_window = None
        
        self.logger = logging.getLogger(__name__)
        self._ui_scale = 1.0
        self._radius = BASE_RADIUS

        # Fade-out animation for hiding
        self.fade_animation = QPropertyAnimation(self, b"windowOpacity")
        self.fade_animation.setDuration(300)  # 300ms fade
        self.fade_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        # Connect signal using Qt.UniqueConnection to prevent duplicate connections
        self.fade_animation.finished.connect(self._on_fade_finished, QtCore.Qt.ConnectionType.UniqueConnection)
        
        # Guard to prevent _on_fade_finished from being called multiple times
        self._fade_finished_processing = False
        self._fade_finished_lock = threading.Lock()
        
        # Guard to prevent hide() from being called multiple times
        self._hide_processing = False
        self._hide_lock = threading.Lock()
        
        # Guard to prevent hide_window() from being called multiple times
        self._hide_window_processing = False
        self._hide_window_lock = threading.Lock()
        
        # Guard to prevent closeEvent() from being called multiple times
        self._close_event_processing = False
        self._close_event_lock = threading.Lock()
        
        # Set window flags — Tool flag hides from taskbar on Windows
        _flags = (
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.FramelessWindowHint
        )
        import sys
        if sys.platform == 'win32':
            _flags |= Qt.WindowType.Tool
        else:
            _flags |= Qt.WindowType.Window  # macOS needs Window flag for proper layering
        self.setWindowFlags(_flags)
        
        # Critical attributes for window behavior
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_X11DoNotAcceptFocus, True)  # Helps on some systems
        
        # Setup UI components after flags
        self.setup_ui()
        self.setup_voice_graphic()
        self.setup_stop_button()
        
        # Connect signals after UI setup
        self.connect_signals()

    def connect_signals(self):
        # Clicking the wave cycles the visual style; log which one is showing.
        wave = getattr(self, "voice_wave", None)
        if wave is not None:
            wave.style_changed.connect(self._on_wave_style_changed)
        # Positioning is handled by Oracle, not by player
        signal_manager.show_player_window.connect(self.show_window)
        # Disconnect first to prevent duplicate connections
        try:
            signal_manager.hide_player_window.disconnect(self.hide_window)
        except (TypeError, RuntimeError):
            pass  # Not connected, that's fine
        signal_manager.hide_player_window.connect(self.hide_window, QtCore.Qt.ConnectionType.UniqueConnection)
        signal_manager.reset_player_window.connect(self.reset)
        signal_manager.player_play.connect(self.on_player_play)
        signal_manager.player_pause.connect(self.on_player_pause)
        signal_manager.player_stop.connect(self.on_player_stop)

    def _on_wave_style_changed(self, style_key: str) -> None:
        """Remember the visualisation and whether it is rotating or held."""
        rotating = bool(getattr(self.voice_wave, "is_rotating", False))
        self.logger.info(
            "[PlayerWindow] Wave style changed: %s (rotating=%s)", style_key, rotating
        )
        try:
            from distr.core import appearance

            appearance.set_player_style(style_key, rotating=rotating)
        except Exception:
            self.logger.debug("[PlayerWindow] Could not persist the wave style", exc_info=True)

    def set_oracle_window(self, oracle_window):
        self.oracle_window = oracle_window
        # Don't position during initialization - oracle will position us when it's ready
        # The oracle will call position_player_window() after it's shown and settled

    def set_ui_scale(self, scale: float) -> None:
        """Size the pill in proportion to the avatar it belongs to.

        ``scale`` 1.0 is the reference avatar size (180 px), which yields the
        original 300x60 pill. Radius, stop button, waveform insets and line
        weights all follow.
        """
        scale = max(MIN_UI_SCALE, min(MAX_UI_SCALE, float(scale or 1.0)))
        if abs(scale - self._ui_scale) < 0.01:
            return
        self._ui_scale = scale
        width = int(round(BASE_WIDTH * scale))
        height = int(round(BASE_HEIGHT * scale))
        self._radius = int(round(BASE_RADIUS * scale))
        self.setFixedSize(width, height)
        self.voice_container.setStyleSheet(
            "#voiceContainer {"
            " background-color: black; border: none;"
            f" border-radius: {self._radius}px;"
            " }"
        )
        wave = getattr(self, "voice_wave", None)
        if wave is not None:
            wave.setGeometry(0, 0, width, height)
            wave.set_ui_scale(scale)
        button = getattr(self, "stop_button", None)
        if button is not None:
            size = int(round(32 * scale))
            button.setFixedSize(size, size)
            button.setIconSize(QSize(int(round(24 * scale)), int(round(24 * scale))))
            button.setStyleSheet(
                "QPushButton {"
                " background-color: transparent;"
                f" border-radius: {size // 2}px;"
                " border: none; }"
                " QPushButton:hover { background-color: rgba(255, 255, 255, 0.15); }"
                " QPushButton:pressed { background-color: rgba(255, 255, 255, 0.30); }"
            )
            button.move(width - int(round(40 * scale)), int(round(14 * scale)))
        self._apply_rounded_window_mask()
        self.update()
        self.logger.debug(
            "[PlayerWindow] UI scale %.2f -> %dx%d (radius %d)",
            scale,
            width,
            height,
            self._radius,
        )

    def setup_ui(self):
        # Set size
        self.setFixedSize(BASE_WIDTH, BASE_HEIGHT)

        # Update font stack to use only system fonts
        self.setStyleSheet("""
            * {
                font-family: Arial, sans-serif;
            }
        """)

        # Create layout
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Create and set up the voice container
        self.voice_container = QtWidgets.QWidget(self)
        self.voice_container.setObjectName("voiceContainer")
        self.voice_container.setStyleSheet("""
            #voiceContainer {
                background-color: black;
                border: none;
                border-radius: 30px;
            }
        """)
        layout.addWidget(self.voice_container)
        self._apply_rounded_window_mask()

    def _apply_rounded_window_mask(self):
        """Clip to the pill so macOS/Windows compositors do not show a light fringe outside the shape."""
        path = QtGui.QPainterPath()
        radius = getattr(self, "_radius", BASE_RADIUS)
        path.addRoundedRect(0, 0, self.width(), self.height(), radius, radius)
        self.setMask(QtGui.QRegion(path.toFillPolygon().toPolygon()))

    def ensure_visibility(self):
        self.show()
        self.windowHandle().setFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        # Draw rounded rectangle
        path = QtGui.QPainterPath()
        radius = getattr(self, "_radius", BASE_RADIUS)
        path.addRoundedRect(0, 0, self.width(), self.height(), radius, radius)
        painter.setClipPath(path)
        # Source: reduce premultiplied fringe on WA_TranslucentBackground (light edge on dark mode).
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Source)
        painter.fillPath(path, QtGui.QColor(0, 0, 0))
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)

    def update_position(self):
        """Update position - delegate to Oracle since it knows its own position"""
        if self.oracle_window and hasattr(self.oracle_window, 'position_player_window'):
            self.oracle_window.position_player_window()
        else:
            # Fallback: center on screen if oracle not available
            screen = QtWidgets.QApplication.primaryScreen()
            if screen:
                screen_geo = screen.geometry()
                x = screen_geo.left() + (screen_geo.width() - self.width()) // 2
                y = screen_geo.top() + (screen_geo.height() - self.height()) // 2
                self.move(x, y)
                self.logger.debug(f"[PlayerWindow] Oracle not available, positioned at screen center: ({x}, {y})")


    def setup_voice_graphic(self):
        """Live 2.5D waveform in place of the old voice.gif playback."""
        self.voice_wave = VoiceWaveDisplay(self.voice_container)
        self.voice_wave.setGeometry(0, 0, self.width(), self.height())
        self.voice_wave.set_ui_scale(self._ui_scale)
        # Start on the visualisation last chosen, in the mode it was left in:
        # either the rotation or one fixed look.
        try:
            from distr.core import appearance

            if appearance.player_rotation():
                # Rotation is its own mode, not just the style key.
                self.voice_wave.restore_rotation()
            else:
                self.voice_wave.set_style_by_key(appearance.player_style(), rotating=False)
        except Exception:
            self.logger.debug("[PlayerWindow] Could not restore the wave style", exc_info=True)

    def setup_stop_button(self):
        self.stop_button = QtWidgets.QPushButton(self.voice_container)
        self.stop_button.setFixedSize(32, 32)
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                border-radius: 16px;
                border: none;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.15);
            }
            QPushButton:pressed {
                background-color: rgba(255, 255, 255, 0.30);
            }
        """)
        
        icon_path = os.path.join(ICONS_DIR, "stop.png")
        self.stop_button.setIcon(QtGui.QIcon(icon_path))
        self.stop_button.setIconSize(QSize(24, 24))
        
        self.stop_button.clicked.connect(self.on_stop_clicked)
        self.stop_button.move(260, 14)

    def reset(self):
        if getattr(self, "voice_wave", None):
            self.voice_wave.reset()

    def on_stop_clicked(self):
        self.logger.info("[ACTION] Stop button clicked - sending interrupt signal")
        # Send interrupt signal to stop TTS playback
        signal_manager.interrupt_tts.emit()
        # Hide the player IMMEDIATELY on click — don't wait for the round-trip
        # through the agent command queue and back via tts_stopped event.
        # This gives the user instant visual feedback.
        self.hide_window_immediate()


    def show_window(self):
        """Show the player window and position it correctly relative to oracle"""
        # Stop any ongoing fade animation
        if self.fade_animation.state() == QPropertyAnimation.State.Running:
            self.fade_animation.stop()

        # Reset hide guards — a new TTS session is starting so any in-flight
        # hide operation from the previous session is no longer relevant.
        # Without this, _fade_finished_processing (set True when the previous
        # fade-out completed) can block the upcoming hide_window() call for
        # this new session, leaving the player open permanently.
        self._hide_window_processing = False
        self._fade_finished_processing = False
        self._hide_processing = False

        # Set opacity to fully visible
        self.setWindowOpacity(1.0)
        
        # First load: position before showing so Qt never maps the window outside
        # known screen bounds, which creates noisy qpa.window warnings on macOS.
        if not self.isVisible():
            if self.oracle_window and hasattr(self.oracle_window, 'position_player_window'):
                self.oracle_window.position_player_window()
            else:
                self.update_position()
            self.show()
        
        # Position - delegate to Oracle (it knows its own position)
        if self.oracle_window and hasattr(self.oracle_window, 'position_player_window'):
            self.oracle_window.position_player_window()
        
        # Ensure visible and on top (it might be offscreen if position failed, but oracle should handle it)
        if not self.isVisible():
            self.show()
        # Don't call raise_() - it can steal focus. Window already has WindowStaysOnTopHint
        # and WA_ShowWithoutActivating, so it will stay on top without activating
        
        # Force a repaint to ensure window is fully rendered
        self.update()
        
        self.logger.info("[PlayerWindow] Window shown and positioned")

    def hide_window(self):
        """Hide the player window with fade-out animation"""
        self._hide_window_with_fade()

    def is_on_screen(self) -> bool:
        """True when the player window is visible or stuck mid-fade."""
        return self.isVisible() or self.windowOpacity() < 0.99

    def hide_window_immediate(self):
        """Hide the player immediately after TTS completes (no fade guards)."""
        if self.fade_animation.state() == QPropertyAnimation.State.Running:
            self.fade_animation.stop()
        self._hide_window_processing = False
        self._fade_finished_processing = False
        self._hide_processing = False
        if getattr(self, "voice_wave", None):
            self.voice_wave.stop()
        super().hide()
        self.setWindowOpacity(1.0)
        self.logger.info("[PlayerWindow] Window hidden immediately")

    def _hide_window_with_fade(self):
        """Hide the player window with fade-out animation"""
        # CRITICAL: Check guard IMMEDIATELY and atomically - silently prevent duplicates
        with self._hide_window_lock:
            if self._hide_window_processing:
                # Already processing - silently skip duplicate call
                return
            # Set flag IMMEDIATELY while holding the lock
            self._hide_window_processing = True
            
            # If already hidden, skip
            if not self.isVisible():
                # Reset flag since we're not processing
                QTimer.singleShot(500, lambda: setattr(self, '_hide_window_processing', False))
                return
            
            # If fade finish is already processing, skip starting a new animation
            # unless the window is still visible (stuck state).
            if self._fade_finished_processing:
                if not self.isVisible():
                    QTimer.singleShot(500, lambda: setattr(self, '_hide_window_processing', False))
                    return
                self._fade_finished_processing = False
            
            # Check if animation is already running - prevent duplicate animation starts
            if self.fade_animation.state() == QPropertyAnimation.State.Running:
                # Reset flag since we're not processing
                QTimer.singleShot(500, lambda: setattr(self, '_hide_window_processing', False))
                return
            
            try:
                
                # Block animation signals while stopping to prevent duplicate finished signals
                # NEVER disconnect/reconnect - keep signal connected always to avoid race conditions
                self.fade_animation.blockSignals(True)
                try:
                    # Stop any ongoing fade animation
                    if self.fade_animation.state() == QPropertyAnimation.State.Running:
                        self.fade_animation.stop()
                        # Reset the guard flag if we stopped an animation
                        self._fade_finished_processing = False
                finally:
                    # Unblock signals before starting new animation
                    self.fade_animation.blockSignals(False)
                
                # Start fade-out animation
                self.fade_animation.setStartValue(1.0)
                self.fade_animation.setEndValue(0.0)
                self.fade_animation.start()
                
                # Reset will be called after fade completes in _on_fade_finished
            finally:
                # Reset guard flag after a delay to allow for any queued signals (500ms to match debounce window)
                QTimer.singleShot(500, lambda: setattr(self, '_hide_window_processing', False))
    
    def _on_fade_finished(self):
        """Called when fade-out animation completes"""
        # CRITICAL: Check guard IMMEDIATELY and atomically - before any other code
        # This must be the very first thing to prevent race conditions
        with self._fade_finished_lock:
            if self._fade_finished_processing:
                # Already processing - skip immediately without any logging to avoid duplicate logs
                return
            # Set flag IMMEDIATELY while holding the lock
            self._fade_finished_processing = True
        
        # Check if window is already hidden - if so, skip
        if not self.isVisible():
            # Reset flag since we're not processing (500ms to match debounce window)
            QTimer.singleShot(500, lambda: setattr(self, '_fade_finished_processing', False))
            return
        
        try:
            self.reset()
            # Call our tracked hide method
            self._hide_with_logging()
            self.setWindowOpacity(1.0)  # Reset opacity for next show
        finally:
            # Reset guard flag after a delay to allow for any queued signals (500ms to match debounce window)
            QTimer.singleShot(500, lambda: setattr(self, '_fade_finished_processing', False))
    
    def _hide_with_logging(self):
        """Internal method to hide window with logging"""
        # CRITICAL: Check guard IMMEDIATELY and atomically - silently prevent duplicates
        with self._hide_lock:
            if self._hide_processing:
                # Already processing - silently skip duplicate call
                return
            # Set flag IMMEDIATELY while holding the lock
            self._hide_processing = True
        
        # Check if window is already hidden - if so, skip
        if not self.isVisible():
            # Reset flag since we're not processing (500ms to match debounce window)
            QTimer.singleShot(500, lambda: setattr(self, '_hide_processing', False))
            return
        
        try:
            if getattr(self, "voice_wave", None):
                self.voice_wave.stop()
            super().hide()
        finally:
            # Reset guard flag after a delay to allow for any queued signals (500ms to match debounce window)
            QTimer.singleShot(500, lambda: setattr(self, '_hide_processing', False))
    
    def hide(self):
        """Override hide() to add logging"""
        self._hide_with_logging()
    
    def setVisible(self, visible):
        """Override setVisible() to track visibility changes"""
        super().setVisible(visible)

    def closeEvent(self, event):
        # CRITICAL: Check guard IMMEDIATELY and atomically - silently prevent duplicates
        with self._close_event_lock:
            if self._close_event_processing:
                # Already processing - silently ignore duplicate call
                event.ignore()
                return
            # Set flag IMMEDIATELY while holding the lock
            self._close_event_processing = True
        
        try:
            self.reset()
            event.ignore()
            self.hide()
        finally:
            # Reset guard flag after a delay to allow for any queued signals (500ms to match debounce window)
            QTimer.singleShot(500, lambda: setattr(self, '_close_event_processing', False))




    def on_player_play(self):
        """Handle player_play signal - start the waveform animation"""
        self.logger.info("[PlayerWindow] on_player_play: starting waveform animation")
        if getattr(self, "voice_wave", None):
            self.voice_wave.start()

    def on_player_pause(self):
        """Handle player_pause signal - freeze the waveform without resetting"""
        self.logger.info("[PlayerWindow] on_player_pause: pausing waveform")
        if getattr(self, "voice_wave", None):
            self.voice_wave.pause()

    def on_player_stop(self):
        """Handle player_stop signal - stop and collapse to the resting axis"""
        self.logger.info("[PlayerWindow] on_player_stop: stopping waveform")
        if getattr(self, "voice_wave", None):
            self.voice_wave.stop()
            self.logger.info("[PlayerWindow] Waveform stopped at resting axis")
