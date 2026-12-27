from PySide6.QtCore import QTimer, QParallelAnimationGroup, QPropertyAnimation, QEasingCurve, Qt, QPoint, Property
from distr.core.utils import load_settings_from_db, save_settings_to_db, get_screens_hash
from distr.core.appearance_defaults import (
    DEFAULT_ORACLE_SIZE_PX,
    DEFAULT_PLAYER_LOCKED,
    DEFAULT_PLAYER_PROPORTION,
    DEFAULT_PLAYER_WIDTH_PX,
)
from distr.core.paths import AVATARS_DIR, ORACLE_DIR
from distr.core.db import get_session, ScreenPosition, Chat
from distr.core.signals import signal_manager
from distr.core.skin_config import EventResponse, MIN_SKIN_SIZE_SCALE, MAX_SKIN_SIZE_SCALE
from distr.core.skin_discovery import get_skin_by_name
from distr.core.skin_migration import migrate_selected_oracle
from distr.core.hotkeys import (
    CHORD_MODIFIERS,
    VALID_HOTKEY_KEYS,
    DEFAULTS as HOTKEY_DEFAULTS,
)
from distr.gui.oracle.animation_player import AnimationPlayer
from distr.gui.oracle.lip_sync import AvatarLipSync
from distr.gui.oracle.chat_bubble import ChatBubbleWidget
from distr.gui.oracle.event_dispatcher import EventHookDispatcher
from distr.gui.oracle.file_drop import FileDropMixin
from distr.gui.oracle.global_ptt_hotkey import GlobalPttHotkeyListener
from distr.gui.oracle.glow_engine import GlowEngine
from distr.gui.oracle.hidden_voice_indicator import HiddenVoiceIndicator
from distr.gui.oracle.menu import MenuTrayMixin, get_available_skins_for_menu
from distr.gui.oracle.lifecycle import LifecycleMixin
from distr.gui.oracle.skin_mixin import OracleSkinMixin
from distr.gui.oracle.voice_state_mixin import OracleVoiceStateMixin
from distr.gui.oracle.hotkey_position_mixin import OracleHotkeyPositionMixin
from distr.gui.oracle.render_strategy import create_renderer
from PySide6 import QtWidgets, QtGui, QtCore
import sys
from PySide6.QtWidgets import QApplication
import logging
import os
import platform
import time


logger = logging.getLogger(__name__)

_DICTATION_HOTKEY_REPRESS_DEBOUNCE_S = 0.25


class _GlobalPttBridge(QtCore.QObject):
    pressed = QtCore.Signal()
    released = QtCore.Signal()
    oracle_size_down = QtCore.Signal()
    oracle_size_up = QtCore.Signal()
    recording_toggle = QtCore.Signal()
    hotkey_action = QtCore.Signal(str)
    dictation_pressed = QtCore.Signal()
    dictation_released = QtCore.Signal()
    ticket_dictation_pressed = QtCore.Signal()
    ticket_dictation_released = QtCore.Signal()


class RoundContainer(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self._round = True  # True for oracle (ellipse), False for avatar (square/transparent)

    def set_round(self, is_round: bool):
        self._round = is_round
        if is_round:
            # Reapply ellipse mask
            path = QtGui.QPainterPath()
            path.addEllipse(0, 0, self.width(), self.height())
            self.setMask(QtGui.QRegion(path.toFillPolygon().toPolygon()))
        else:
            self.clearMask()
        self.update()

    def paintEvent(self, event):
        if not self._round:
            return  # Transparent — nothing to paint
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        # Match dark UI / chroma edges: white backing reads as a light halo on dark desktops.
        painter.setBrush(QtGui.QColor(0, 0, 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.drawEllipse(self.rect())

    def resizeEvent(self, event):
        if not self._round:
            self.clearMask()
            return
        path = QtGui.QPainterPath()
        path.addEllipse(0, 0, self.width(), self.height())
        mask = QtGui.QRegion(path.toFillPolygon().toPolygon())
        self.setMask(mask)

class _RotatingHourglassWidget(QtWidgets.QWidget):
    """Soft animated hourglass (egg timer) with flowing sand and 180-degree flip."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self._phase = 0.0  # 0.0..0.72 sand flows, 0.72..1.0 smooth 180-degree flip
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(16)  # ~60 fps
        self._timer.timeout.connect(self._tick)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.0062) % 1.0
        self.update()

    def setVisible(self, visible: bool) -> None:
        super().setVisible(visible)
        if visible:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def _current_angle(self) -> float:
        if self._phase < 0.72:
            return 0.0
        t = (self._phase - 0.72) / 0.28
        eased = t * t * (3.0 - 2.0 * t)
        return eased * 180.0

    def _sand_progress(self) -> float:
        if self._phase >= 0.72:
            return 1.0
        return min(1.0, max(0.0, self._phase / 0.72))

    def paintEvent(self, event) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()
        size = max(24.0, min(w, h) * 0.30)
        half_h = size * 0.50
        bulb_w = size * 0.34
        waist_w = size * 0.045
        cap_w = size * 0.44
        cap_h = max(2.4, size * 0.085)
        glass_top = -half_h + cap_h * 0.6
        glass_bot = half_h - cap_h * 0.6

        painter.translate(w / 2.0, h / 2.0)
        painter.rotate(self._current_angle())

        # Soft curved top and bottom glass bulbs
        top_bulb = QtGui.QPainterPath()
        top_bulb.moveTo(-bulb_w, glass_top)
        top_bulb.lineTo(bulb_w, glass_top)
        top_bulb.cubicTo(bulb_w, glass_top * 0.30, waist_w * 2.2, -size * 0.05, waist_w, 0.0)
        top_bulb.lineTo(-waist_w, 0.0)
        top_bulb.cubicTo(-waist_w * 2.2, -size * 0.05, -bulb_w, glass_top * 0.30, -bulb_w, glass_top)
        top_bulb.closeSubpath()

        bot_bulb = QtGui.QPainterPath()
        bot_bulb.moveTo(-waist_w, 0.0)
        bot_bulb.lineTo(waist_w, 0.0)
        bot_bulb.cubicTo(waist_w * 2.2, size * 0.05, bulb_w, glass_bot * 0.30, bulb_w, glass_bot)
        bot_bulb.lineTo(-bulb_w, glass_bot)
        bot_bulb.cubicTo(-bulb_w, glass_bot * 0.30, -waist_w * 2.2, size * 0.05, -waist_w, 0.0)
        bot_bulb.closeSubpath()

        # Subtle frosted glass fill
        glass_fill = QtGui.QColor(255, 255, 255, 26)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(glass_fill)
        painter.drawPath(top_bulb)
        painter.drawPath(bot_bulb)

        # Animated sand (clipped smoothly inside each curved bulb)
        flow = self._sand_progress()
        sand_color = QtGui.QColor(255, 255, 255, 205)

        # Top sand drains down toward waist
        top_level = 1.0 - flow
        if top_level > 0.01:
            painter.save()
            painter.setClipPath(top_bulb)
            sand_top_y = glass_top * (top_level ** 0.75)
            painter.setBrush(sand_color)
            painter.drawRect(QtCore.QRectF(-bulb_w, sand_top_y, bulb_w * 2.0, -sand_top_y + 1.0))
            painter.restore()

        # Bottom sand builds up as a soft mound
        if flow > 0.01:
            painter.save()
            painter.setClipPath(bot_bulb)
            mound_h = glass_bot * (flow ** 0.72) * 0.88
            mound_y = glass_bot - mound_h
            mound = QtGui.QPainterPath()
            mound.moveTo(-bulb_w, glass_bot + 1.0)
            mound.lineTo(-bulb_w, mound_y + mound_h * 0.25)
            mound.quadTo(0.0, mound_y - mound_h * 0.22, bulb_w, mound_y + mound_h * 0.25)
            mound.lineTo(bulb_w, glass_bot + 1.0)
            mound.closeSubpath()
            painter.setBrush(sand_color)
            painter.drawPath(mound)
            painter.restore()

        # Falling sand stream while draining
        if 0.02 < flow < 0.97:
            stream_pen = QtGui.QPen(QtGui.QColor(255, 255, 255, 195))
            stream_pen.setWidthF(max(1.2, size * 0.045))
            stream_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            painter.setPen(stream_pen)
            mound_tip_y = glass_bot - glass_bot * (flow ** 0.72) * 0.75
            painter.drawLine(QtCore.QPointF(0.0, 0.0), QtCore.QPointF(0.0, mound_tip_y))

        # Soft glass outline
        outline_pen = QtGui.QPen(QtGui.QColor(255, 255, 255, 220))
        outline_pen.setWidthF(max(1.5, size * 0.065))
        outline_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        outline_pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
        painter.setPen(outline_pen)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawPath(top_bulb)
        painter.drawPath(bot_bulb)

        # Soft pill-shaped top and bottom caps
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(255, 255, 255, 230))
        radius = cap_h / 2.0
        painter.drawRoundedRect(QtCore.QRectF(-cap_w, -half_h, cap_w * 2.0, cap_h), radius, radius)
        painter.drawRoundedRect(QtCore.QRectF(-cap_w, half_h - cap_h, cap_w * 2.0, cap_h), radius, radius)

        painter.end()


class OracleWindow(
    FileDropMixin,
    MenuTrayMixin,
    LifecycleMixin,
    OracleSkinMixin,
    OracleVoiceStateMixin,
    OracleHotkeyPositionMixin,
    QtWidgets.QMainWindow,
):

    def __init__(self, about_window, player_window, chat_manager, eula_window=None, parent=None):
        super().__init__(parent)
        self._updating_menu = False
        self.is_exiting = False  # Flag to track exit state
        self._global_ptt_bridge = _GlobalPttBridge(self)
        self._global_ptt_listener = None

        # Check for DEBUG environment variable
        debug_env = os.environ.get('DEBUG', '').strip().upper()
        self.debug_mode = debug_env == 'TRUE'
        
        self.settings = load_settings_from_db()
        
        # Initialize size from settings — normalise legacy slider-scale values
        # (4–10) that were stored before the pixel-value fix.
        _raw_size = self.settings.get('sphere_size') or DEFAULT_ORACLE_SIZE_PX
        if _raw_size <= 10:
            _raw_size = _raw_size * 20  # slider-scale → pixels
        self.content_size = max(80, min(400, _raw_size))  # clamp to sane range
        self.shadow_size = int(self.content_size * 0.022)  # ~3px at 120px
        self.stroke_width = int(self.content_size * 0.033)  # ~4px at 120px
        
        self.total_size = self.content_size + 2 * (self.shadow_size + self.stroke_width)
        
        # Setup window flags and attributes
        # Tool flag keeps the oracle off the Windows taskbar, but on macOS it causes
        # the window (and all child windows) to hide when focus moves to another app.
        _flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        if platform.system() == 'Windows':
            _flags |= Qt.WindowType.Tool
        self.setWindowFlags(_flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        
        # Enable drag and drop
        self.setAcceptDrops(True)
        
        # Add screen change detection
        self.screen_watcher = QTimer()
        self.screen_watcher.timeout.connect(self.check_screen_changes)
        self.screen_watcher.start(1000)  # Check every second
        self.current_screens_hash = get_screens_hash()
        logging.debug(f"Oracle init - Current screens hash: {self.current_screens_hash}")
        
        self.player_window = player_window
        self.chat_manager = chat_manager
        self.about_window = about_window
        self.eula_window = eula_window  # Will be set after EULA window is created
        self._last_dictation_hotkey_release_mono = 0.0
        self._hidden_dictation_processing = False
        # Connect the OracleWindow's move event to trigger PlayerWindow position update
        self.moveEvent = self.on_move_event

        signal_manager.change_oracle.connect(self.cycle_oracle)
        signal_manager.change_oracle_previous.connect(self.cycle_oracle_previous)
        signal_manager.show_oracle.connect(self.show_oracle)
        signal_manager.hide_oracle.connect(self.hide_oracle)

        signal_manager.enable_tray.connect(self.enable_tray)
        signal_manager.disable_tray.connect(self.disable_tray)
        signal_manager.enable_hands_free.connect(self.enable_hands_free)
        signal_manager.disable_hands_free.connect(self.disable_hands_free)
        signal_manager.hands_free_mode_changed.connect(self._on_hands_free_mode_changed)
        
        # Connect EULA acceptance signal to update menu
        signal_manager.eula_accepted.connect(self.on_eula_accepted)
        
        # Connect to STT state signals - GUI reacts to STT, not controls it
        signal_manager.stt_ready.connect(self.on_stt_ready)
        signal_manager.stt_capture_started.connect(self.on_stt_capture_started)
        signal_manager.stt_capture_stopped.connect(self.on_stt_capture_stopped)
        signal_manager.stt_hands_free_glow_on.connect(self.on_hands_free_glow_on)
        signal_manager.stt_hands_free_glow_off.connect(self.on_hands_free_glow_off)
        
        # Reset stt_ready when agent reloads (new STT service needs to initialize)
        signal_manager.agent_reload_started.connect(self.on_agent_reload)
        
        # Connect to dictation signals
        signal_manager.dictation_started.connect(self.on_dictation_started)
        signal_manager.dictation_stopped.connect(self.on_dictation_stopped)
        signal_manager.dictation_processing_started.connect(self.on_dictation_processing_started)
        signal_manager.dictation_processing_finished.connect(self.on_dictation_processing_finished)
        signal_manager.shortcut_settings_changed.connect(self._on_shortcut_settings_changed)
        
        # Window flags already set above — don't call setWindowFlags again
        # as it recreates the native window and can break on-top state on macOS.
        # NOTE: Do NOT add Qt.WindowType.Tool — it causes the oracle and all child
        # windows (about, settings) to hide when focus moves to another app on macOS.
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)

        # Alpha must stay 0 until GlowEngine drives a visible ring; non-zero here
        # draws a semi-transparent stroke that composites as a light halo on dark desktops.
        self._shadow_color = QtGui.QColor(0, 0, 0, 0)

        # Legacy animation group — kept as empty stub for lifecycle.py cleanup
        self.animation_group = QParallelAnimationGroup(self)

        screen = QtWidgets.QApplication.primaryScreen().geometry()
        x_position = screen.width() - self.total_size - 40
        y_position = (screen.height() - self.total_size) // 2

        self.setGeometry(x_position, y_position, self.total_size, self.total_size)

        self.dragging = False
        self.offset = QtCore.QPoint()
        
        # Hold-to-talk state
        self.hold_to_talk_active = False
        self.ptt_pulse_timer = QTimer()  # kept for stop() calls in drag/release handlers
        self.ptt_requested = False
        self.stt_ready = False
        self._startup_loading = True
        self._voice_capture_blocked_not_listening = False
        self._listening_blocked_prompt = None
        
        # Dictation state
        self.is_dictating = False
        
        # Delay timer for PTT interrupt - prevents accidental interrupts from quick clicks/double-clicks
        self.ptt_delay_timer = QTimer()
        self.ptt_delay_timer.setSingleShot(True)  # Only fire once
        self.ptt_delay_timer.timeout.connect(self._on_ptt_delay_complete)
        self.ptt_delay_ms = 300  # Delay in milliseconds before sending interrupt

        # If stt_ready is lost on first boot, do not block PTT forever.
        self._stt_ready_safety_timer = QTimer()
        self._stt_ready_safety_timer.setSingleShot(True)
        self._stt_ready_safety_timer.timeout.connect(self._on_stt_ready_safety_timeout)
        self._stt_ready_safety_timer.start(10000)

        self.round_container = RoundContainer(self)
        self.round_container.setGeometry(self.shadow_size + self.stroke_width, 
                                         self.shadow_size + self.stroke_width, 
                                         self.content_size, 
                                         self.content_size)
        # Make round_container transparent to mouse events so they pass through to OracleWindow
        self.round_container.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self.gif_label = QtWidgets.QLabel(self.round_container)
        self.gif_label.setGeometry(0, 0, self.content_size, self.content_size)
        self.gif_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        # Don't use setScaledContents — frame handlers do manual scaling/cropping
        # Make gif_label transparent to mouse events so they pass through to OracleWindow
        self.gif_label.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self._loading_label = _RotatingHourglassWidget(self.round_container)
        self._loading_label.setGeometry(0, 0, self.content_size, self.content_size)
        self._loading_label.raise_()

        self.movie = None  # Will be set by load_oracle_animation if needed

        # Initialize state variables BEFORE creating menu
        self.is_listening = self.settings.get('last_listening_state', True)
        self.is_hands_free = self.settings.get('hands_free_mode', False)

        # Initialize menu items before creating menu
        self.menu = None
        self.chat_id_menu_item = None
        
        # Connect to chat manager signals with proper order
        self.chat_manager = chat_manager
        self.chat_manager.current_chat_changed.connect(self.update_chat_id_menu)
        
        # Also connect to global signal manager for cross-component updates
        signal_manager.current_chat_changed.connect(self.update_chat_id_menu)
        
        # Create the shared menu first
        self.menu = self.create_menu()
        
        # Then create tray icon with the menu
        self.tray_icon = QtWidgets.QSystemTrayIcon(self)
        self.create_tray_icon()
        
        # Update initial chat ID display
        current_chat_id = self.chat_manager.get_current_chat()
        if current_chat_id:
            QTimer.singleShot(0, lambda: self.update_chat_id_menu(current_chat_id))

        self.oracle_visible = self.settings.get('oracle_visible', True)
        self._hidden_tts_active = False
        self._hidden_voice_indicator = HiddenVoiceIndicator()
        
        # ── SKIN-DRIVEN COMPONENTS ──────────────────────────────────────
        # Active skin config (loaded from skin.json)
        self._skin_config = None  # type: SkinConfig | None
        self._skin_folder = "oracle"  # current skin folder name

        # Instantiate skin-driven components
        self._glow_engine = GlowEngine(self)
        self._glow_engine.glow_updated.connect(self._on_glow_updated)

        self._animation_player = AnimationPlayer(self)
        self._animation_player.frame_ready.connect(self._on_skin_frame_ready)

        self._last_raw_skin_pixmap = None
        self._lip_sync = AvatarLipSync(on_viseme_changed=self._on_lip_sync_viseme_changed)

        # WebM view for avatar skins (uses QWebEngineView for VP9 alpha transparency)
        self._webm_view = None  # Created lazily when an avatar skin is loaded

        self._chat_bubble = ChatBubbleWidget()

        self._event_dispatcher = EventHookDispatcher(signal_manager, self)
        self._event_dispatcher.event_hook_fired.connect(self._on_event_hook_fired)

        self._render_strategy = None  # type: RenderStrategy | None

        # Load skin config on init
        self._load_skin_config()

        # Connect the direct oracle change signal (skin change from settings)
        signal_manager.direct_oracle_change.connect(self._on_direct_oracle_change)
        signal_manager.voice_player_scale_changed.connect(self._on_voice_player_scale_changed)
        signal_manager.skin_config_updated.connect(self._on_skin_config_updated)

        # Connect dispatcher signals now that signal_manager is available
        self._event_dispatcher.connect_signals()
        self._global_ptt_bridge.pressed.connect(self._on_global_ptt_pressed)
        self._global_ptt_bridge.released.connect(self._on_global_ptt_released)
        self._global_ptt_bridge.oracle_size_down.connect(self._on_global_oracle_size_down)
        self._global_ptt_bridge.oracle_size_up.connect(self._on_global_oracle_size_up)
        self._global_ptt_bridge.recording_toggle.connect(self._on_global_recording_toggle)
        self._global_ptt_bridge.hotkey_action.connect(self._on_global_hotkey_action)
        self._global_ptt_bridge.dictation_pressed.connect(self._on_dictation_hotkey_pressed)
        self._global_ptt_bridge.dictation_released.connect(self._on_dictation_hotkey_released)
        self._global_ptt_bridge.ticket_dictation_pressed.connect(self._on_ticket_dictation_hotkey_pressed)
        self._global_ptt_bridge.ticket_dictation_released.connect(self._on_ticket_dictation_hotkey_released)
        self._setup_global_ptt_hotkey()

        if self.settings.get('restore_position'):
            self.restore_screen_position()
        else:
            # If restore_position is disabled, use default position (60px left of center)
            self.set_default_position()

        self._recording_just_stopped = False  # Flag to prevent menu after stopping recording
        
        # Connect to recording signals
        signal_manager.action_recording_started.connect(self._on_recording_started)
        signal_manager.action_recording_stopped.connect(self._on_recording_stopped)

        # Connect position and size signals
        signal_manager.oracle_position_changed.connect(self.handle_position_change)
        # signal_manager.sphere_size_changed.connect(self.update_sphere_size)

        if self.oracle_visible:
            self.show()
            self.raise_()
            self.activateWindow()
        else:
            self._hidden_voice_indicator.set_oracle_hidden(True)
            self._sync_hidden_voice_indicator()
        
        # On macOS, ensure the window stays on top using NSWindow level
        # Qt's WindowStaysOnTopHint can lose effect when other apps go fullscreen
        # or when the window is hidden and reshown.
        if platform.system() == 'Darwin':
            QTimer.singleShot(100, self._ensure_macos_on_top)
            # Periodically re-assert on-top — macOS can demote the window level
            # when other apps activate or spaces change.
            self._on_top_timer = QTimer()
            self._on_top_timer.timeout.connect(self._ensure_macos_on_top)
            self._on_top_timer.start(5000)  # Every 5 seconds
        
        # Position player window after oracle is shown and settled
        QTimer.singleShot(500, self._position_player_after_show)

        signal_manager.oracle_size_changed.connect(self.update_size)

        # Initialize the state properly
        self.initialize_listening_state()
        self._set_startup_loading(True)

    def _set_startup_loading(self, loading: bool) -> None:
        """Dim oracle and show centered loading text until STT/agent is ready."""
        self._startup_loading = loading
        if hasattr(self, "_loading_label"):
            self._loading_label.setVisible(loading)
            if loading:
                self._loading_label.raise_()
        self._apply_unfocused_opacity()

    def initialize_listening_state(self):
        """Initialize the listening and hands-free states based on saved settings."""
        startup_state = self.settings.get('startup_listening_state', 'remember')
        
        if startup_state == 'remember':
            # Use the last saved state
            should_listen = self.settings.get('last_listening_state', True)
        elif startup_state == 'stop':
            should_listen = False
        elif startup_state == 'start':
            should_listen = True
        else:
            should_listen = True  # Default to listening if something goes wrong
        
        # Initialize hands-free state
        should_hands_free = self.settings.get('hands_free_mode', False)
        
        # Update the UI and states
        if should_listen:
            self.enable_tray()
        else:
            self.disable_tray()
        
        if should_hands_free:
            self.enable_hands_free()
        else:
            self.disable_hands_free()
        
        logging.info(f"Initialized listening state: {should_listen}")
        logging.info(f"Initialized hands-free state: {should_hands_free} (PTT mode: {not should_hands_free})")

