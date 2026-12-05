from PyQt6.QtCore import QTimer, QParallelAnimationGroup, QPropertyAnimation, QEasingCurve, Qt, QPoint, pyqtProperty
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
from distr.gui.oracle.chat_bubble import ChatBubbleWidget
from distr.gui.oracle.event_dispatcher import EventHookDispatcher
from distr.gui.oracle.file_drop import FileDropMixin
from distr.gui.oracle.global_ptt_hotkey import GlobalPttHotkeyListener
from distr.gui.oracle.glow_engine import GlowEngine
from distr.gui.oracle.hidden_voice_indicator import HiddenVoiceIndicator
from distr.gui.oracle.menu import MenuTrayMixin, get_available_skins_for_menu
from distr.gui.oracle.lifecycle import LifecycleMixin
from distr.gui.oracle.render_strategy import create_renderer
from PyQt6 import QtWidgets, QtGui, QtCore
import sys
from PyQt6.QtWidgets import QApplication
import logging
import os
import platform
import time


logger = logging.getLogger(__name__)

_DICTATION_HOTKEY_REPRESS_DEBOUNCE_S = 0.25


class _GlobalPttBridge(QtCore.QObject):
    pressed = QtCore.pyqtSignal()
    released = QtCore.pyqtSignal()
    oracle_size_down = QtCore.pyqtSignal()
    oracle_size_up = QtCore.pyqtSignal()
    recording_toggle = QtCore.pyqtSignal()
    hotkey_action = QtCore.pyqtSignal(str)
    dictation_pressed = QtCore.pyqtSignal()
    dictation_released = QtCore.pyqtSignal()
    ticket_dictation_pressed = QtCore.pyqtSignal()
    ticket_dictation_released = QtCore.pyqtSignal()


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


class OracleWindow(FileDropMixin, MenuTrayMixin, LifecycleMixin, QtWidgets.QMainWindow):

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

    # ------------------------------------------------------------------
    # Skin-driven component methods
    # ------------------------------------------------------------------

    def _load_skin_config(self):
        """Load the active skin config from settings, run migration, set up components."""
        selected = self.settings.get('selected_oracle', '')
        migrated = migrate_selected_oracle(selected)
        self._skin_folder = migrated

        result = get_skin_by_name(AVATARS_DIR, migrated)
        if result is not None:
            _folder, config = result
            self._skin_config = config
        else:
            # Fallback to oracle skin
            logger.warning("Skin '%s' not found, falling back to 'oracle'", migrated)
            self._skin_folder = "oracle"
            result = get_skin_by_name(AVATARS_DIR, "oracle")
            if result is not None:
                _folder, config = result
                self._skin_config = config
            else:
                logger.error("Default oracle skin not found — skin system disabled")
                self._skin_config = None
                return

        # Set up renderer
        self._apply_saved_oracle_background(self._skin_config)
        self._render_strategy = create_renderer(self._skin_config)

        # Restore per-skin saved size on startup (the per-skin store tracks
        # the last size the user chose for each skin independently).
        try:
            from distr.core.db.skin_sizes import get_skin_size
            saved_size = get_skin_size(self._skin_folder, self._skin_config.rendering.default_size_px)
            if saved_size != self.content_size:
                self.content_size = saved_size
                settings = load_settings_from_db()
                settings['sphere_size'] = saved_size
                save_settings_to_db(settings)
        except Exception:
            pass

        # Apply geometry (padding, mask, container shape) for the skin type
        self._apply_skin_geometry()

        # Configure dispatcher with the loaded config
        self._event_dispatcher.set_skin_config(self._skin_config)

        # Load the idle animation
        idle_resp = self._skin_config.events.get("idle")
        if idle_resp:
            self._play_animation(idle_resp)

        self._schedule_hot_animation_preload()

        logger.info("Loaded skin config: %s (type=%s)", self._skin_config.name, self._skin_config.type)

    def _schedule_hot_animation_preload(self):
        """Warm shortcut and TTS animations after startup without changing state."""
        if self._skin_config is None or self._skin_config.type != "avatar":
            return
        skin_folder = self._skin_folder
        hot_hooks = (
            "ptt_active",
            "dictation",
            "ticket_dictation",
            "hands_free_listening",
            "talking",
            "thinking",
            "recording_action",
        )
        for index, hook in enumerate(hot_hooks):
            response = self._skin_config.events.get(hook)
            if response is None:
                continue

            def _preload(resp=response, expected_folder=skin_folder, hook_name=hook):
                if self._skin_folder != expected_folder or self._skin_config is None:
                    return
                rendering = self._skin_config.rendering
                extract_size = int(self.content_size * max(rendering.image_scale, 1.0))
                self._animation_player.set_size(extract_size, extract_size)
                self._animation_player.set_device_pixel_ratio(self.devicePixelRatioF())
                path = os.path.join(AVATARS_DIR, expected_folder, resp.animation)
                if not os.path.exists(path):
                    return
                started = time.perf_counter()
                self._animation_player.preload(
                    path,
                    playback=resp.playback,
                    chroma_key=rendering.chroma_key,
                    chroma_threshold=rendering.chroma_threshold,
                )
                logger.info(
                    "[ORACLE] preloaded hook=%s animation=%s in %.1fms",
                    hook_name,
                    resp.animation,
                    (time.perf_counter() - started) * 1000,
                )

            QTimer.singleShot(2200 + index * 500, _preload)

    def _apply_saved_oracle_background(self, config):
        if self._skin_folder != "oracle":
            return
        from distr.core.services.settings_service import active_oracle_background

        filename = active_oracle_background()
        if filename and os.path.isfile(os.path.join(AVATARS_DIR, "oracle", filename)):
            for event in config.events.values():
                event.animation = filename

    def _on_voice_player_scale_changed(self, prefs):
        """Player-size controls changed: re-scale and reposition the live pill."""
        if isinstance(prefs, dict):
            self._voice_player_prefs = {
                "proportion": float(prefs.get("proportion") or DEFAULT_PLAYER_PROPORTION),
                "px": int(prefs.get("px", DEFAULT_PLAYER_WIDTH_PX) or 0),
                "locked": bool(prefs.get("locked", DEFAULT_PLAYER_LOCKED)),
            }
        if getattr(self, "player_window", None) and self.isVisible():
            self.position_player_window()

    def _on_skin_config_updated(self, skin_folder: str):
        """Re-read the active skin's config after it was edited in settings.

        Only the behaviour config is replaced: no renderer swap, no resize, so
        flipping a switch in Settings > Skins takes effect on the next event
        without the avatar flickering.
        """
        if skin_folder and skin_folder != self._skin_folder:
            return
        result = get_skin_by_name(AVATARS_DIR, self._skin_folder)
        if result is None:
            logger.warning("[ORACLE] skin config reload failed for '%s'", self._skin_folder)
            return
        _folder, config = result
        self._apply_saved_oracle_background(config)
        self._skin_config = config
        if getattr(self, "_event_dispatcher", None) is not None:
            self._event_dispatcher.set_skin_config(self._skin_config)
        logger.info("[ORACLE] Skin config reloaded for '%s'", self._skin_folder)

    def _on_direct_oracle_change(self, skin_name: str):
        """Handle skin change from settings — reload config and recreate components."""
        logger.info("Direct oracle change to skin: %s", skin_name)
        migrated = migrate_selected_oracle(skin_name)

        # Track whether the skin folder is actually changing so we only
        # apply the per-skin saved size when switching to a *different* skin.
        # Re-selecting the same skin (e.g. after changing its animation in
        # settings) should preserve the user's current working size.
        previous_skin_folder = self._skin_folder
        skin_changed = (migrated != self._skin_folder)
        logger.info("Direct oracle change: skin_changed=%s previous=%s content_size=%d",
                       skin_changed, previous_skin_folder, self.content_size)

        result = get_skin_by_name(AVATARS_DIR, migrated)
        if result is None:
            logger.warning("Skin '%s' not found on change, ignoring", migrated)
            return

        _folder, config = result
        self._skin_folder = migrated
        self._apply_saved_oracle_background(config)
        if not skin_changed and config == self._skin_config:
            return
        self._skin_config = config

        # Restore the saved size — only when actually switching to a different
        # skin.  Applying the per-skin size on re-select of the same skin
        # unexpectedly resizes the window (e.g. oracle per-skin size of 80px
        # overriding the current 180px working size).
        #
        # Also persist the *previous* skin's size before switching away so the
        # per-skin store stays up-to-date with the user's last chosen size.
        if skin_changed:
            try:
                from distr.core.db.skin_sizes import set_skin_size
                if previous_skin_folder:
                    set_skin_size(previous_skin_folder, self.content_size)
            except Exception:
                pass
            try:
                from distr.core.db.skin_sizes import get_skin_size
                saved_size = get_skin_size(migrated, config.rendering.default_size_px)
                if saved_size != self.content_size:
                    self.content_size = saved_size
                    settings = load_settings_from_db()
                    settings['sphere_size'] = saved_size
                    save_settings_to_db(settings)
            except Exception:
                pass

        # Recreate renderer
        self._render_strategy = create_renderer(self._skin_config)

        # Update dispatcher config
        self._event_dispatcher.set_skin_config(self._skin_config)

        # Stop current glow and animation
        self._glow_engine.stop()
        self._stop_all_animation()

        # Load idle animation for the new skin
        idle_resp = self._skin_config.events.get("idle")
        if idle_resp:
            self._play_animation(idle_resp)
        self._schedule_hot_animation_preload()

        # No idle ring — GlowEngine + hooks own visible glow; non-zero alpha here caused a gray rim.
        self._shadow_color = QtGui.QColor(0, 0, 0, 0)

        # Apply geometry (padding, mask, container shape) for the new skin type
        self._apply_skin_geometry()

        # Apply unfocused opacity for the new skin
        self._apply_unfocused_opacity()

        self.update()

        logger.info("Switched to skin: %s (type=%s)", self._skin_config.name, self._skin_config.type)

        try:
            from distr.core.integrations.telegram.remote_skin import notify_remote_skin_changed

            idle_resp = self._skin_config.events.get("idle")
            notify_remote_skin_changed(
                folder_name=self._skin_folder,
                skin_name=self._skin_config.name,
                skin_type=self._skin_config.type,
                idle_animation=idle_resp.animation if idle_resp else None,
            )
        except Exception:
            logger.debug("Remote skin notify skipped after direct oracle change", exc_info=True)

    def _on_event_hook_fired(self, new_hook: str, previous_hook: str):
        """Execute the Event_Response for the newly fired hook.

        This is the main integration point — when the EventHookDispatcher
        fires a hook, we look up the Event_Response and apply all its fields:
        animation, glow, show_player, show_chat_bubble.
        """
        self._sync_hidden_voice_indicator(new_hook)
        if self._skin_config is None:
            return

        response = self._event_dispatcher.get_event_response(new_hook)
        if response is None and new_hook == "ticket_dictation":
            base_response = self._event_dispatcher.get_event_response("dictation")
            response = EventResponse(
                animation=(base_response.animation if base_response else "9.webm"),
                show_player=False,
                show_chat_bubble=False,
                glow=True,
                glow_color=(168, 85, 247),
                glow_speed=900,
                glow_style="pulse",
                tray_icon="default",
                playback=(base_response.playback if base_response else "loop"),
            )
        if response is None:
            logger.info("[ORACLE] No Event_Response for hook '%s' — keeping current state", new_hook)
            self._apply_ambient_hands_free_glow()
            return

        logger.info("[ORACLE] Executing hook '%s' (prev='%s') → animation=%s, glow=%s",
                     new_hook, previous_hook, response.animation, response.glow)

        try:
            from distr.core.integrations.telegram.remote_skin import notify_remote_avatar_state

            notify_remote_avatar_state(
                folder_name=self._skin_folder,
                hook=new_hook,
                animation=response.animation,
                playback=response.playback,
            )
        except Exception:
            logger.debug("Remote avatar state notify skipped", exc_info=True)

        # 1. Check for transition animation
        transition_file = self._event_dispatcher.get_transition(previous_hook, new_hook)
        if transition_file:
            trans_path = os.path.join(AVATARS_DIR, self._skin_folder, transition_file)
            if os.path.exists(trans_path):
                # Play transition first, then switch to main animation
                # For now, play transition inline (could be async later)
                logger.debug("Playing transition: %s", transition_file)

        # 2. Switch main animation (skip if same file already playing)
        anim_path = os.path.join(AVATARS_DIR, self._skin_folder, response.animation)
        current_anim = getattr(self, '_current_anim_path', None)
        if anim_path != current_anim:
            self._play_animation(response)

        # 3. Apply glow via GlowEngine. When hands-free is on and this hook has
        # no glow of its own (thinking / tts_response), keep the continuous-mode
        # glow running instead of stopping it — otherwise every TTS start would
        # stop and restart the breathing animation.
        self._glow_engine.apply(self._effective_glow_response(response))
        self._apply_ambient_hands_free_glow()

        # 4. Show player window (hiding is handled by the event queue on TTS completion)
        if response.show_player:
            if hasattr(self, 'player_window') and self.player_window:
                self.position_player_window()
                signal_manager.show_player_window.emit()

        # 5. Show/hide chat bubble
        if response.show_chat_bubble:
            self._chat_bubble.show_text("...")
            self._chat_bubble.reposition(self.geometry())
        else:
            self._chat_bubble.hide_bubble()

        # 6. Update tray icon based on tray_icon field
        if response.tray_icon and response.tray_icon != "default":
            self._update_tray_icon_for_event(response.tray_icon)

    def _on_glow_updated(self, color_tuple, alpha):
        """Receive glow tick from GlowEngine and repaint the glow ring."""
        r, g, b = color_tuple
        self._shadow_color = QtGui.QColor(r, g, b, int(255 * alpha))
        self.update()

    def _on_skin_frame_ready(self, pixmap):
        """Receive a frame from the AnimationPlayer and display it."""
        if pixmap.isNull() or self.content_size <= 0:
            logger.warning("_on_skin_frame_ready: skipped — isNull=%s content_size=%s",
                           pixmap.isNull(), self.content_size)
            return

        scale = 1.0
        offset_x = 0
        offset_y = 0
        if self._skin_config and self._skin_config.rendering:
            r = self._skin_config.rendering
            scale = r.image_scale
            offset_x = r.image_offset_x
            offset_y = r.image_offset_y

        # pixmap.scaled() and copy() work in physical pixels.
        # content_size is in logical pixels, so multiply by DPR for correct sizing
        # on HiDPI / Retina displays (DPR=2 → physical = 2×logical).
        dpr = max(1.0, pixmap.devicePixelRatio())
        content_phys = int(self.content_size * dpr)

        if scale <= 1.0:
            fitted = pixmap
            if fitted.width() != content_phys or fitted.height() != content_phys:
                fitted = pixmap.scaled(
                    content_phys, content_phys,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
            fitted.setDevicePixelRatio(dpr)
            self.gif_label.setPixmap(fitted)
        else:
            scaled_size = int(content_phys + (content_phys * (scale - 1.0)))
            scaled = pixmap
            if scaled.width() != scaled_size or scaled.height() != scaled_size:
                scaled = pixmap.scaled(
                    scaled_size, scaled_size,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
            center = scaled.rect().center()
            center += QtCore.QPoint(int(offset_x * dpr), int(offset_y * dpr))
            target_rect = QtCore.QRect(0, 0, content_phys, content_phys)
            target_rect.moveCenter(center)
            target_rect = target_rect.intersected(scaled.rect())
            cropped = scaled.copy(target_rect)
            cropped.setDevicePixelRatio(dpr)
            self.gif_label.setPixmap(cropped)


    def _stop_legacy_movie(self):
        """Stop and disconnect the legacy QMovie so it doesn't fight with AnimationPlayer."""
        if hasattr(self, 'movie') and self.movie:
            try:
                self.movie.stop()
                try:
                    self.movie.frameChanged.disconnect()
                except TypeError:
                    pass
            except Exception as e:
                logger.warning("Error stopping legacy movie: %s", e)
            self.gif_label.setMovie(None)
            self.movie = None

    def _stop_all_animation(self):
        """Stop all animation sources (AnimationPlayer, WebMView, legacy QMovie)."""
        self._animation_player.stop()
        self._stop_legacy_movie()
        if self._webm_view is not None:
            self._webm_view.stop()
            self._webm_view.hide()
        self._current_anim_path = None

    def _play_animation(self, response):
        """Play the animation from an EventResponse.

        Passes chroma_key from the skin rendering config to the AnimationPlayer
        so WebM frames get background removal at extraction time.
        """
        anim_path = os.path.join(AVATARS_DIR, self._skin_folder, response.animation)
        if not os.path.isfile(anim_path):
            still = os.path.splitext(anim_path)[0] + ".webp"
            anim_path = still if os.path.isfile(still) else os.path.join(ORACLE_DIR, "6.webm")
            if not os.path.isfile(anim_path):
                logger.warning("No Oracle artwork available for %s", response.animation)
                self._stop_all_animation()
                self.gif_label.clear()
                return

        # Stop any WebMView if it was previously used
        if self._webm_view is not None:
            self._webm_view.stop()
            self._webm_view.hide()

        self.gif_label.show()
        self._stop_legacy_movie()

        # Get chroma-key from skin config
        chroma_key = None
        chroma_threshold = 35
        image_scale = 1.0
        if self._skin_config and self._skin_config.rendering:
            chroma_key = self._skin_config.rendering.chroma_key
            chroma_threshold = self._skin_config.rendering.chroma_threshold
            image_scale = self._skin_config.rendering.image_scale

        # Extract frames at the scaled size so downscaling (not upscaling) happens
        # in _on_skin_frame_ready, avoiding pixelation
        extract_size = int(self.content_size * max(image_scale, 1.0))
        logger.info("_play_animation: anim=%s content_size=%d image_scale=%.2f extract_size=%d dpr=%.2f",
                     response.animation, self.content_size, image_scale, extract_size, self.devicePixelRatioF())
        self._animation_player.set_size(extract_size, extract_size)
        self._animation_player.set_device_pixel_ratio(self.devicePixelRatioF())
        self._animation_player.load(
            anim_path,
            playback=response.playback,
            chroma_key=chroma_key,
            chroma_threshold=chroma_threshold,
        )
        self._animation_player.play()
        self._current_anim_path = anim_path
        logger.info("_play_animation: playing %s (%d frames)", anim_path, len(self._animation_player._webm_player._frames) if self._animation_player._webm_player else 0)

    def _apply_skin_geometry(self):
        """Recalculate padding, window size, and container geometry based on skin config.

        Reads rendering config fields (border, shadow, shape) to determine
        padding, mask shape, container clipping, and background transparency.
        """
        if self._skin_config is None:
            return

        r = self._skin_config.rendering
        has_border = r.border
        has_shadow = r.shadow
        is_round = r.shape == "round"

        if has_border or has_shadow:
            self.shadow_size = max(3, int(self.content_size * 0.033))
            self.stroke_width = max(4, int(self.content_size * 0.045))
        else:
            self.shadow_size = 0
            self.stroke_width = 0

        self.total_size = self.content_size + 2 * (self.shadow_size + self.stroke_width)

        logger.debug("_apply_skin_geometry: content_size=%d total_size=%d border=%s shadow=%s round=%s",
                     self.content_size, self.total_size, has_border, has_shadow, is_round)

        # Resize window
        self.setFixedSize(self.total_size, self.total_size)

        # Reposition container and label
        offset = self.shadow_size + self.stroke_width
        self.round_container.setGeometry(offset, offset, self.content_size, self.content_size)
        self.gif_label.setGeometry(0, 0, self.content_size, self.content_size)
        if hasattr(self, "_loading_label"):
            self._loading_label.setGeometry(0, 0, self.content_size, self.content_size)
            if getattr(self, "_startup_loading", False):
                self._loading_label.raise_()

        # Resize WebMView if it exists
        if self._webm_view is not None:
            self._webm_view.set_size(self.content_size, self.content_size)

        # Update round container shape (drives ellipse clip vs no clip)
        self.round_container.set_round(is_round)

        # Transparent label background when skin config says no border
        if not has_border:
            self.gif_label.setStyleSheet("background: transparent;")
        else:
            self.gif_label.setStyleSheet("")

        # Apply mask
        if self._render_strategy is not None:
            mask = self._render_strategy.create_mask(self.total_size, self.total_size)
            self.setMask(mask)

    def _update_tray_icon_for_event(self, tray_icon_name: str):
        """Update tray icon based on Event_Response tray_icon field."""
        from distr.core.paths import ICONS_DIR
        icon_map = {
            "recording": "tray-recording.png",
            "disabled": "tray-disabled.png",
            "default": "tray.png",
        }
        icon_file = icon_map.get(tray_icon_name, "tray.png")
        icon_path = os.path.join(ICONS_DIR, icon_file)
        if os.path.exists(icon_path) and hasattr(self, 'tray_icon') and self.tray_icon:
            self.tray_icon.setIcon(QtGui.QIcon(icon_path))

    def enable_tray(self):
        """Enable listening and update tray icon (respects recording state)"""
        self.is_listening = True
        self.listen_action.setChecked(True)
        self.listen_action.setText("Listening")
        signal_manager.voice_set_is_listening.emit(True)
        self._update_tray_icon()
        self.save_listening_state()

    def disable_tray(self):
        """Disable listening and update tray icon (respects recording state)"""
        self.is_listening = False
        self.listen_action.setChecked(False)
        self.listen_action.setText("Not Listening")
        signal_manager.voice_set_is_listening.emit(False)
        # Fire idle hook to reset visuals via skin system
        self._event_dispatcher.fire_hook("idle", trigger="oracle:disable_tray")
        self._update_tray_icon()
        self.save_listening_state()

    def save_listening_state(self):
        """Save the current listening state to settings"""
        try:
            settings = load_settings_from_db()
            settings['last_listening_state'] = self.is_listening
            save_settings_to_db(settings)
            logging.debug(f"Saved listening state: {self.is_listening}")
        except Exception as e:
            logging.error(f"Error saving listening state: {e}")

    def _mark_voice_capture_blocked_not_listening(self):
        """Remember that the user tried to speak while listening was off."""
        if self._is_listening_blocked_prompt_open():
            return
        self._voice_capture_blocked_not_listening = True

    def _is_listening_blocked_prompt_open(self) -> bool:
        msg = getattr(self, "_listening_blocked_prompt", None)
        if msg is None:
            return False
        try:
            return msg.isVisible()
        except RuntimeError:
            self._listening_blocked_prompt = None
            return False

    def _maybe_prompt_enable_listening_on_release(self):
        """On key/button release, offer to turn listening back on if capture was blocked."""
        if not getattr(self, "_voice_capture_blocked_not_listening", False):
            return
        self._voice_capture_blocked_not_listening = False
        if self.is_listening:
            return
        if self._is_listening_blocked_prompt_open():
            return
        self._prompt_enable_listening_after_blocked_capture()

    def _prompt_enable_listening_after_blocked_capture(self):
        """Ask whether to enable listening after a blocked PTT/dictation attempt."""
        if self._is_listening_blocked_prompt_open():
            try:
                self._listening_blocked_prompt.raise_()
                self._listening_blocked_prompt.activateWindow()
            except Exception:
                pass
            return

        msg = QtWidgets.QMessageBox(self)
        msg.setWindowTitle("Not Listening")
        msg.setText("The agent wasn't listening, so nothing was captured.")
        msg.setInformativeText("Turn on listening now?")
        msg.setIcon(QtWidgets.QMessageBox.Icon.Question)
        msg.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No
        )
        msg.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Yes)
        try:
            self._keep_dialog_on_oracle_screen(msg)
        except Exception:
            pass

        self._listening_blocked_prompt = msg

        def _clear_prompt(*_args):
            if getattr(self, "_listening_blocked_prompt", None) is msg:
                self._listening_blocked_prompt = None

        msg.finished.connect(_clear_prompt)
        if msg.exec() == QtWidgets.QMessageBox.StandardButton.Yes:
            self.enable_tray()

    def _sync_hands_free_menu_state(self):
        """Keep the explicit label and check state aligned with runtime state."""
        action = getattr(self, "hands_free_action", None)
        if action is None:
            return
        enabled = bool(self.is_hands_free)
        action.setChecked(enabled)
        action.setText(f"Hands-Free Mode: {'ON' if enabled else 'OFF'}")

    def enable_hands_free(self, *, persist: bool = True, notify_agent: bool = True):
        """Enable hands-free mode and start the glow (oracle only — avatar skins have glow: false)."""
        if not self.is_listening:
            logging.warning("Cannot enable hands-free mode when listening is disabled")
            self._sync_hands_free_menu_state()
            return
        self.is_hands_free = True
        if persist:
            self.save_hands_free_state()
        self._sync_hands_free_menu_state()
        if notify_agent:
            signal_manager.hands_free_command_requested.emit(True, False)
        signal_manager.hands_free_mode_changed.emit(True)
        # Fire the hands-free hook — oracle skins will glow, avatar skins won't (glow: false in skin.json)
        self._event_dispatcher.fire_hook("hands_free_listening", trigger="oracle:enable_hands_free")
        # If the agent is mid-think, the mode hook is hidden; light the ambient
        # indicator anyway so the mode is visible immediately.
        ambient = getattr(self, "_apply_ambient_hands_free_glow", None)
        if callable(ambient):
            ambient()

    def disable_hands_free(
        self,
        *,
        clear_pending_restore: bool = False,
        persist: bool = True,
        notify_agent: bool = True,
    ):
        """Disable hands-free mode.

        When the user explicitly turns hands-free off, also clear any pending
        dictation-time restore so a later stale restore signal cannot light the
        Oracle back up unexpectedly.
        """
        import traceback as _tb

        _caller = next(
            (f"{fr.filename.rsplit('/', 1)[-1]}:{fr.lineno}:{fr.name}" for fr in reversed(_tb.extract_stack()[:-1])),
            "unknown",
        )
        logging.warning(
            "[ORACLE] disable_hands_free (notify_agent=%s persist=%s clear_pending_restore=%s) from %s",
            notify_agent, persist, clear_pending_restore, _caller,
        )
        self.is_hands_free = False
        if persist:
            self.save_hands_free_state()
        self._sync_hands_free_menu_state()
        # Revert the hands-free hook now that the mode is off
        self._event_dispatcher.revert_hook("hands_free_listening", trigger="oracle:disable_hands_free")
        if self._event_dispatcher.get_current_hook() == "hands_free_listening":
            logging.warning("[ORACLE] hands-free hook still active after disable - forcing idle")
            self._event_dispatcher.force_idle("hands_free_disable_safety")
        # A hidden-mode change emits no hook transition, so clear/replace the
        # ambient glow explicitly. Otherwise a blue glow could stick while the
        # newly visible hook (e.g. thinking) has no glow of its own.
        refresh_glow = getattr(self, "_refresh_visible_glow", None)
        if callable(refresh_glow):
            refresh_glow()
        try:
            if notify_agent:
                signal_manager.hands_free_command_requested.emit(False, clear_pending_restore)
            signal_manager.hands_free_mode_changed.emit(False)
        except RuntimeError:
            # Qt may already have destroyed the shared signal object while the
            # window is completing shutdown. The local mode and glow state are
            # already safe, so do not turn teardown into an application error.
            logging.debug("[ORACLE] signal manager unavailable during hands-free shutdown")

    def save_hands_free_state(self):
        """Save the current hands-free state to settings"""
        try:
            previous = load_settings_from_db() or {}
            updated = {'hands_free_mode': self.is_hands_free}
            if bool(previous.get('hands_free_mode')) != self.is_hands_free:
                updated['voice_processing_mode'] = 'auto'
            save_settings_to_db(updated)
            app_settings = getattr(QApplication.instance(), 'settings', None)
            if isinstance(app_settings, dict):
                app_settings.update(updated)
            logging.debug(f"Saved hands-free state: {self.is_hands_free}")
        except Exception as e:
            logging.error(f"Error saving hands-free state: {e}")
        self._refresh_voice_processing_menu_state()

    def toggle_hands_free(self):
        """Toggle hands-free mode"""
        if self.hands_free_action.isChecked():
            self.enable_hands_free()
        else:
            self.disable_hands_free(clear_pending_restore=True)

    def start_hold_to_talk(self):
        """
        Request STT to start capturing (PTT activated).
        
        When mouse is clicked down, this triggers:
        1. Visual feedback immediately (UI update)
        2. Immediately sends:
           - STT interruption (via stt_service.set_ptt_active(True))
           - TTS/LLM interruption (InterruptionFrame sent to KILL audio)
        
        ONLY works when hands-free mode is OFF (PTT mode).
        When hands-free mode is ON, VAD handles interruptions automatically.
        """
        logging.info(f"[ORACLE] start_hold_to_talk called: hands_free={self.is_hands_free}, dragging={self.dragging}")
        
        # Check if agent process is alive
        app = QtWidgets.QApplication.instance()
        if hasattr(app, 'agent_process'):
            if app.agent_process is None or not app.agent_process.is_alive():
                logging.warning("[ORACLE] Agent process is dead or missing. Reloading agent session...")
                self.stt_ready = False  # Reset STT ready state before reload
                app.reload_agent_session()
                return
        
        # Disable PTT if Hands-Free is active - VAD handles interruptions in hands-free mode
        if self.is_hands_free:
            logging.warning(
                "[ORACLE] Push-to-talk ignored - Hands-Free is ON (VAD handles interruption)"
                "(right-click oracle → turn Hands-Free OFF to use click-and-hold PTT)"
            )
            return

        # Check if STT service has finished loading (model ready)
        if not self.stt_ready:
            logging.warning(
                "[ORACLE] Push-to-talk ignored - STT not ready yet "
                "(model loading or agent reloading; will auto-enable within ~10s)"
            )
            return

        if self.ptt_requested:
            logging.warning("[ORACLE] Push-to-talk was still marked requested; forcing cleanup before new press")
            try:
                signal_manager.push_to_talk_stop.emit()
            except Exception:
                pass
            self.ptt_requested = False
            self._cleanup_ptt()
        if not self.is_listening or self.dragging:
            if not self.is_listening and not self.dragging:
                self._mark_voice_capture_blocked_not_listening()
            logging.info(f"[ORACLE] Push-to-talk NOT requested - conditions not met (listening={self.is_listening}, dragging={self.dragging})")
            return

        # Visual feedback via skin system
        logging.info("[ORACLE] PTT: firing ptt_active hook")
        self.hold_to_talk_active = True
        self._event_dispatcher.fire_hook("ptt_active", trigger="oracle:ptt_mouse_down")

        # Arm capture on mouse-down. Delaying this used to make presses shorter
        # than the debounce window disappear without ever reaching STT.
        logging.info("[ORACLE] Emitting push_to_talk_start immediately")
        signal_manager.push_to_talk_start.emit()
        self.ptt_requested = True
        self._dismiss_tts_player_for_capture("ptt_press")
    
    def _on_ptt_delay_complete(self):
        """
        Called when PTT delay timer completes - actually sends the interrupt signal.
        Only called if the mouse button is still held down after the delay.
        """
        # Guard against release/start races: if the user already released PTT,
        # a queued timer callback must not re-trigger capture/glow.
        if not self.hold_to_talk_active:
            logging.info("[ORACLE] PTT delay completed after release - skipping stale start")
            return
        # Check if we're still in a valid state to send the interrupt
        if self.ptt_requested:
            # Already sent, ignore
            return
        if self.dragging:
            # User started dragging, don't send interrupt
            logging.info("[ORACLE] PTT delay completed but dragging started - not sending interrupt")
            return
        
        # Emit signal that triggers:
        # - STT interruption (via stt_service.set_ptt_active(True))
        # - TTS/LLM interruption (InterruptionFrame sent to KILL audio)
        # ONLY when hands-free mode is OFF (PTT mode)
        logging.info(f"[ORACLE] PTT delay completed - emitting push_to_talk_start (will send InterruptionFrame to interrupt)")
        signal_manager.push_to_talk_start.emit()
        self.ptt_requested = True
        logging.info("[ORACLE] Sent push_to_talk_start request to STT")

    def stop_hold_to_talk(self):
        """Request STT to stop capturing (PTT released)."""
        logging.info(f"[ORACLE] stop_hold_to_talk: hold_to_talk={self.hold_to_talk_active}, "
                     f"ptt_requested={self.ptt_requested}, current_hook={self._event_dispatcher.get_current_hook()}")
        
        # Cancel delay timer if still running
        if self.ptt_delay_timer.isActive():
            logging.info("[ORACLE] stop_hold_to_talk: cancelling delay timer")
            self.ptt_delay_timer.stop()
        
        # Emit stop signal if PTT was actually requested
        if self.ptt_requested:
            self.ptt_requested = False
            logging.info("[ORACLE] stop_hold_to_talk: emitting push_to_talk_stop")
            signal_manager.push_to_talk_stop.emit()
        
        # Always clean up PTT state and revert hook
        self._cleanup_ptt()
        self._reconcile_interaction_visual_state("ptt_release")
        self._maybe_prompt_enable_listening_on_release()

    def _apply_immediate_release_visual(self):
        """Reset the glow and border instantly when the user releases the mouse."""
        self._cleanup_ptt()

    def _dismiss_tts_player_for_capture(self, reason: str):
        """Hide/stop the TTS player immediately when voice capture starts."""
        try:
            logging.info("[ORACLE] %s: dismissing TTS player before voice capture", reason)
            if hasattr(self, 'player_window') and self.player_window and hasattr(self.player_window, 'hide_window_immediate'):
                self.player_window.hide_window_immediate()
            else:
                signal_manager.player_stop.emit()
                signal_manager.emit_hide_player_window()
            signal_manager.interrupt_tts.emit()
        except Exception as exc:
            logging.debug("[ORACLE] Could not dismiss TTS player for %s: %s", reason, exc)

    def _reconcile_interaction_visual_state(self, reason: str) -> None:
        """Repair stale capture visuals from the authoritative runtime flags.

        Interaction events can finish while a higher-priority state is visible.
        Clear every inactive interaction hook from the dispatcher while
        preserving independently active agent states such as thinking, TTS,
        and recording.
        """
        dispatcher = self._event_dispatcher
        current = dispatcher.get_current_hook()
        interaction_hooks = {
            "dictation",
            "ticket_dictation",
            "ptt_active",
            "hands_free_listening",
        }

        if bool(getattr(self, "is_dictating", False)) or bool(
            getattr(self, "_dictation_hotkey_active", False)
        ):
            expected = current if current in {"dictation", "ticket_dictation"} else "dictation"
        elif bool(getattr(self, "hold_to_talk_active", False)) or bool(
            getattr(self, "ptt_requested", False)
        ):
            expected = "ptt_active"
        elif bool(getattr(self, "is_hands_free", False)):
            expected = "hands_free_listening"
        else:
            expected = "idle"

        stale_hooks = interaction_hooks if expected == "idle" else interaction_hooks - {expected}
        clear_hooks = getattr(dispatcher, "clear_hooks", None)
        if callable(clear_hooks):
            clear_hooks(
                stale_hooks,
                trigger=f"oracle:interaction_reconcile:{reason}:clear_stale",
            )
        elif current in stale_hooks:
            # Compatibility for lightweight dispatchers used by embedders and
            # tests. The production dispatcher always supports clear_hooks.
            dispatcher.force_idle(f"interaction_reconcile:{reason}")
        current = dispatcher.get_current_hook()

        if current == expected:
            logging.debug(
                "[ORACLE] interaction visual reconciled (%s): hook=%s",
                reason,
                current,
            )
            return

        if expected == "idle":
            logging.debug(
                "[ORACLE] interaction visual check (%s): preserving non-interaction hook=%s",
                reason,
                current,
            )
            return

        logging.warning(
            "[ORACLE] interaction visual mismatch (%s): current=%s expected=%s; repairing",
            reason,
            current,
            expected,
        )
        dispatcher.fire_hook(expected, trigger=f"oracle:interaction_reconcile:{reason}")

    def _cleanup_ptt(self):
        """Clean up all PTT state — reverts hook, resets flags."""
        current = self._event_dispatcher.get_current_hook()
        prev = self._event_dispatcher.get_previous_hook()
        logging.info(f"[ORACLE] _cleanup_ptt: current_hook={current}, previous_hook={prev}, "
                     f"hold_to_talk={self.hold_to_talk_active}, ptt_requested={self.ptt_requested}")
        self.hold_to_talk_active = False
        # Force revert — if we're on ptt_active, go back to previous
        # If we're on something else (shouldn't happen), force idle
        if current == "ptt_active":
            self._event_dispatcher.force_revert()
            logging.info(f"[ORACLE] _cleanup_ptt: reverted to {self._event_dispatcher.get_current_hook()}")
        self.update()
    
    def on_stt_ready(self):
        """React to STT service being fully initialized (model loaded) - PTT is now safe to use."""
        was_ready = self.stt_ready
        self.stt_ready = True
        # Cancel safety timer if it's running
        if hasattr(self, '_stt_ready_safety_timer') and self._stt_ready_safety_timer.isActive():
            self._stt_ready_safety_timer.stop()
        if not was_ready:
            logging.info("[ORACLE] ✅ STT service ready - PTT is now ENABLED (was disabled)")
        else:
            logging.info("[ORACLE] ✓ STT service ready - PTT already enabled")
        self._set_startup_loading(False)
    
    def on_agent_reload(self):
        """React to agent session being reloaded - reset STT ready state."""
        logging.info("[ORACLE] Agent reloading - resetting STT ready state (will wait for new stt_ready event)")
        self.stt_ready = False
        self._set_startup_loading(True)
        self.ptt_requested = False  # Reset stuck PTT state on reload
        # Safety timer: if stt_ready event doesn't arrive within 10s, force-enable PTT
        # This prevents PTT from being permanently blocked if the event is lost
        if not hasattr(self, '_stt_ready_safety_timer'):
            self._stt_ready_safety_timer = QTimer()
            self._stt_ready_safety_timer.setSingleShot(True)
            self._stt_ready_safety_timer.timeout.connect(self._on_stt_ready_safety_timeout)
        self._stt_ready_safety_timer.start(10000)  # 10 seconds

    def _on_stt_ready_safety_timeout(self):
        """Force-enable PTT if stt_ready event was never received after reload."""
        if not self.stt_ready:
            logging.warning("[ORACLE] ⚠️ STT ready safety timeout - force-enabling PTT (stt_ready event was lost)")
            self.stt_ready = True
        self._set_startup_loading(False)
    
    def on_stt_capture_started(self):
        """React to STT confirming it started capturing - confirm visual feedback"""
        logging.info("[ORACLE] ✓ STT confirmed capture started")
        if getattr(self, "is_dictating", False) or getattr(self, "_dictation_hotkey_active", False):
            logging.info("[ORACLE] STT capture started for dictation - keeping dictation visual state")
            return
        if not self.hold_to_talk_active and not self.ptt_requested:
            logging.info("[ORACLE] Ignoring stale STT capture started after PTT release")
            return
        # Skin system already handling visuals via ptt_active hook
        if not self.hold_to_talk_active:
            self.hold_to_talk_active = True
            self._event_dispatcher.fire_hook("ptt_active", trigger="oracle:stt_capture_started")

    def on_stt_capture_stopped(self):
        """React to STT confirming it stopped capturing - stop visual feedback"""
        logging.info("[ORACLE] ✓ STT confirmed capture stopped")
        
        # CRITICAL: Only stop the glow if the user has actually released the button
        # If hold_to_talk_active is still True, the user is still holding down PTT
        # and we should keep the glow active (STT might have stopped for other reasons like interruption)
        if not self.hold_to_talk_active:
            # Release normally clears the visual first. Reconcile anyway because
            # this backend acknowledgement is the final recovery point for a
            # missed or out-of-order UI transition.
            logging.info("[ORACLE] User already released capture - verifying visual state")
            self._reconcile_interaction_visual_state("stt_capture_stopped_after_release")
            return
        
        # Check if PTT is still requested (user still holding button)
        # If ptt_requested is True, the user is still holding down the button
        # and we should NOT stop the glow
        if self.ptt_requested:
            logging.info("[ORACLE] PTT still active (user holding button) - keeping glow active despite STT stop")
            return
        
        # Only stop if PTT was actually released
        logging.info("[ORACLE] PTT was released - stopping visual pulse")
        self.hold_to_talk_active = False
        self.ptt_pulse_timer.stop()
        logging.info("[ORACLE] Push-to-talk pulsing animation stopped (from STT)")
        self._reconcile_interaction_visual_state("stt_capture_stopped")

    def on_hands_free_glow_on(self):
        """Enable the slow glow when STT reports hands-free listening."""
        logging.info("[ORACLE] STT requested hands-free glow ON (is_hands_free=%s)", self.is_hands_free)
        if not self.is_hands_free:
            logging.info("[ORACLE] Ignoring stale hands-free glow ON while hands-free mode is OFF")
            return
        self._event_dispatcher.fire_hook("hands_free_listening", trigger="oracle:stt_hands_free_glow_on")

    def on_hands_free_glow_off(self):
        """Disable the glow when STT reports hands-free listening off.
        
        Only revert the hook if hands-free mode was actually disabled.
        If still in hands-free mode, this is just a speech pause — keep the glow active
        so the user always sees that continuous listening is on.
        """
        logging.info("[ORACLE] STT requested hands-free glow OFF (is_hands_free=%s)", self.is_hands_free)
        if not self.is_hands_free:
            # Hands-free was disabled — fully revert
            self._event_dispatcher.revert_hook("hands_free_listening", trigger="oracle:stt_hands_free_glow_off")
        # else: still in continuous mode — keep the glow on, just a speech pause



    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        content_rect = QtCore.QRect(self.shadow_size + self.stroke_width, 
                                    self.shadow_size + self.stroke_width, 
                                    self.content_size, 
                                    self.content_size)

        # Render strategy drives round vs square painting
        if self._render_strategy is not None:
            self._render_strategy.paint(painter, content_rect)

        # Glow ring — only for oracle type skins (stroke only; leave brush clear so we
        # don't re-fill with the last OracleRenderer brush).
        # Kept deliberately thin: the rings are drawn on the border rather than
        # ballooning outward, so the glow reads as a slim rim, not a halo.
        is_oracle = self._skin_config and self._skin_config.type == "oracle"
        if is_oracle and self._shadow_color.alpha() > 0:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            base_color = QtGui.QColor(self._shadow_color)
            glow_rect = QtCore.QRectF(content_rect).adjusted(-self.stroke_width * 0.3,
                                                             -self.stroke_width * 0.3,
                                                             self.stroke_width * 0.3,
                                                             self.stroke_width * 0.3)
            for width_factor, alpha_factor in ((1.8, 0.16), (1.1, 0.30), (0.6, 0.60)):
                color = QtGui.QColor(base_color)
                color.setAlpha(max(0, min(255, int(base_color.alpha() * alpha_factor))))
                glow_pen = QtGui.QPen(
                    color,
                    max(1, int(self.stroke_width * width_factor)),
                    QtCore.Qt.PenStyle.SolidLine,
                    QtCore.Qt.PenCapStyle.RoundCap,
                    QtCore.Qt.PenJoinStyle.RoundJoin
                )
                painter.setPen(glow_pen)
                painter.drawEllipse(glow_rect)



    def resizeEvent(self, event):
        if self._render_strategy is not None:
            mask = self._render_strategy.create_mask(self.total_size, self.total_size)
            self.setMask(mask)
        else:
            path = QtGui.QPainterPath()
            path.addEllipse(0, 0, self.total_size, self.total_size)
            self.setMask(QtGui.QRegion(path.toFillPolygon().toPolygon()))

    def changeEvent(self, event):
        """Handle window activation changes for unfocused opacity."""
        if event.type() in (QtCore.QEvent.Type.ActivationChange,):
            self._apply_unfocused_opacity()
        super().changeEvent(event)

    def _apply_unfocused_opacity(self):
        """Set window opacity based on focus state and skin config."""
        if getattr(self, "_startup_loading", False):
            self.setWindowOpacity(0.6)
            return
        if (self._skin_config is None
                or self._skin_config.type != "oracle"
                or not self._skin_config.rendering.unfocused_opacity_enabled):
            self.setWindowOpacity(1.0)
            return
        if self.isActiveWindow():
            self.setWindowOpacity(1.0)
        else:
            self.setWindowOpacity(max(0.05, min(1.0, self._skin_config.rendering.unfocused_opacity)))

    def mousePressEvent(self, event):
        logging.info(f"mousePressEvent: button={event.button()}, hands_free={self.is_hands_free}")
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.offset = event.position().toPoint()
            self.dragging = False
            self.start_hold_to_talk()
        elif event.button() == QtCore.Qt.MouseButton.RightButton:
            # Update menu state before showing to ensure it's current
            self._update_recording_menu_state()
            self.menu.exec(event.globalPosition().toPoint())

    def cycle_oracle(self):
        self._cycle_oracle_background(1)

    def cycle_oracle_previous(self):
        self._cycle_oracle_background(-1)

    def _cycle_oracle_background(self, delta: int):
        if not self._check_eula_accepted() or self._skin_folder != "oracle" or self._skin_config is None:
            return

        oracle_dir = os.path.join(AVATARS_DIR, "oracle")
        files = sorted(
            (name for name in os.listdir(oracle_dir) if name.endswith((".webm", ".gif"))),
            key=lambda name: (int(os.path.splitext(name)[0]) if os.path.splitext(name)[0].isdigit()
                              else float("inf"), name),
        )
        if not files:
            return

        idle = self._skin_config.events.get("idle")
        current = idle.animation if idle else None
        index = files.index(current) if current in files else (-1 if delta > 0 else 0)
        from distr.core.services.settings_service import update_oracle_background
        update_oracle_background(files[(index + delta) % len(files)])


    def mouseMoveEvent(self, event):
        if not self.dragging and self.is_hands_free and hasattr(self, 'offset'):
            move_distance = (event.position().toPoint() - self.offset).manhattanLength()
            if move_distance > 5:
                logging.info(f"[PTT GUI] Switching to drag mode (moved {move_distance}px)")
                self.dragging = True
                if self.ptt_delay_timer.isActive():
                    self.ptt_delay_timer.stop()
                if self.hold_to_talk_active or self.ptt_requested:
                    self._cleanup_ptt()

        if self.dragging:
            if not hasattr(self, '_drag_notified'):
                self._drag_notified = True
            
            new_position = event.globalPosition().toPoint() - self.offset
            self.move(new_position)

    def mouseReleaseEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            logging.info(f"[ORACLE] mouseReleaseEvent: dragging={self.dragging}, "
                         f"hold_to_talk={self.hold_to_talk_active}, "
                         f"current_hook={self._event_dispatcher.get_current_hook()}")
            if self.ptt_delay_timer.isActive():
                self.ptt_delay_timer.stop()
            if not self.dragging:
                self.stop_hold_to_talk()
            else:
                # Drag ended — emit stop signal if needed, then clean up
                if self.ptt_requested:
                    self.ptt_requested = False
                    signal_manager.push_to_talk_stop.emit()
                self._cleanup_ptt()
                self._reconcile_interaction_visual_state("ptt_drag_release")
            
            # Safety: if hook is still ptt_active after cleanup, force idle
            if self._event_dispatcher.get_current_hook() == "ptt_active":
                logging.warning("[ORACLE] mouseReleaseEvent: hook still ptt_active after cleanup — deactivating")
                self._event_dispatcher.revert_hook("ptt_active", trigger="oracle:ptt_mouse_release_safety")
            
            self.dragging = False
            if hasattr(self, '_drag_notified'):
                delattr(self, '_drag_notified')

        if self.settings.get('restore_position'):
            self.save_current_position()

    def _setup_global_ptt_hotkey(self):
        """Initialize global keyboard combo listener for PTT."""
        if self._global_ptt_listener is None:
            self._global_ptt_listener = GlobalPttHotkeyListener(
                on_combo_pressed=lambda: self._global_ptt_bridge.pressed.emit(),
                on_combo_released=lambda: self._global_ptt_bridge.released.emit(),
                get_enabled=self._is_global_ptt_hotkey_enabled,
                get_combo=self._get_global_ptt_hotkey_combo,
                get_size_down_combo=self._get_oracle_size_down_hotkey_combo,
                get_size_up_combo=self._get_oracle_size_up_hotkey_combo,
                get_record_toggle_combo=self._get_recording_hotkey_combo,
                get_action_combos=self._get_hotkey_action_combos,
                on_size_down=lambda: self._global_ptt_bridge.oracle_size_down.emit(),
                on_size_up=lambda: self._global_ptt_bridge.oracle_size_up.emit(),
                on_record_toggle=lambda: self._global_ptt_bridge.recording_toggle.emit(),
                on_hotkey_action=lambda action_name: self._global_ptt_bridge.hotkey_action.emit(action_name),
                get_dictation_combo=self._get_dictation_hotkey_combo,
                on_dictation_pressed=lambda: self._global_ptt_bridge.dictation_pressed.emit(),
                on_dictation_released=lambda: self._global_ptt_bridge.dictation_released.emit(),
                get_ticket_dictation_combo=self._get_ticket_dictation_hotkey_combo,
                on_ticket_dictation_pressed=lambda: self._global_ptt_bridge.ticket_dictation_pressed.emit(),
                on_ticket_dictation_released=lambda: self._global_ptt_bridge.ticket_dictation_released.emit(),
            )
            self._global_ptt_listener.start()

    def shutdown_global_ptt_hotkey(self):
        """Stop global keyboard listener during app shutdown."""
        if self._global_ptt_listener is not None:
            self._global_ptt_listener.stop()

    def _on_shortcut_settings_changed(self):
        """Reload live shortcut state after Settings saves hotkey changes."""
        try:
            self.settings = load_settings_from_db()
        except Exception as exc:
            logger.warning("[HOTKEY] Failed to reload shortcut settings: %s", exc)

        self._invalidate_hotkey_action_combos_cache()

        if self._global_ptt_listener is None:
            self._setup_global_ptt_hotkey()
            logger.info("[HOTKEY] Shortcut settings changed; global listener started")
            return

        self._global_ptt_listener.refresh()
        logger.info("[HOTKEY] Shortcut settings changed; live listener state refreshed")
        if hasattr(self, "update_menu"):
            self.update_menu()

    def _is_global_ptt_hotkey_enabled(self) -> bool:
        try:
            current_settings = load_settings_from_db()
            return bool(current_settings.get("global_ptt_hotkey_enabled", True))
        except Exception:
            return bool(self.settings.get("global_ptt_hotkey_enabled", True))

    def _get_global_ptt_hotkey_combo(self):
        """Return the PTT modifier set parsed from ``global_ptt_hotkey_combo``.

        The combo string (e.g. ``option_command``, ``control_command_option``) is
        split on ``_`` and each token that is a valid modifier name is kept.
        """
        valid_mods = {"option", "command", "control", "shift"}
        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings

        combo_str = str(current_settings.get("global_ptt_hotkey_combo", HOTKEY_DEFAULTS["global_ptt_hotkey_combo"]) or "").strip().lower()
        parts = {p for p in combo_str.split("_") if p in valid_mods}
        return parts if parts else {"option", "command"}

    def _on_global_ptt_pressed(self):
        """Map global key hold to regular PTT press behavior."""
        self.start_hold_to_talk()

    def _on_global_ptt_released(self):
        """Map global key release to regular PTT release behavior."""
        self.stop_hold_to_talk()
        # Safety: if the oracle hook is still ptt_active after cleanup (e.g. race
        # between delay timer and key release), force it back to idle so the
        # animation never gets stuck glowing.
        if self._event_dispatcher.get_current_hook() == "ptt_active":
            logging.warning("[ORACLE] _on_global_ptt_released: hook still ptt_active — deactivating")
            self._event_dispatcher.revert_hook("ptt_active", trigger="oracle:global_ptt_hotkey_release_safety")
        self.update()

    def _get_oracle_size_down_hotkey_combo(self):
        valid_modifiers = CHORD_MODIFIERS
        valid_keys = VALID_HOTKEY_KEYS
        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings

        modifier = str(current_settings.get("oracle_size_hotkey_decrease_modifier", HOTKEY_DEFAULTS["oracle_size_hotkey_decrease_modifier"])).strip().lower()
        key = str(current_settings.get("oracle_size_hotkey_decrease_key", "") or "").strip().lower()
        if modifier not in valid_modifiers:
            modifier = HOTKEY_DEFAULTS["oracle_size_hotkey_decrease_modifier"]
        if key and key not in valid_keys:
            key = HOTKEY_DEFAULTS["oracle_size_hotkey_decrease_key"]
        return (modifier, key)

    def _get_oracle_size_up_hotkey_combo(self):
        valid_modifiers = CHORD_MODIFIERS
        valid_keys = VALID_HOTKEY_KEYS
        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings

        modifier = str(current_settings.get("oracle_size_hotkey_increase_modifier", HOTKEY_DEFAULTS["oracle_size_hotkey_increase_modifier"])).strip().lower()
        key = str(current_settings.get("oracle_size_hotkey_increase_key", "") or "").strip().lower()
        if modifier not in valid_modifiers:
            modifier = HOTKEY_DEFAULTS["oracle_size_hotkey_increase_modifier"]
        if key and key not in valid_keys:
            key = HOTKEY_DEFAULTS["oracle_size_hotkey_increase_key"]
        return (modifier, key)

    def _normalize_oracle_scale(self, raw_size):
        """Normalize persisted pixels or a legacy slider value."""
        try:
            value = int(raw_size)
        except Exception:
            value = 9
        if value > MAX_SKIN_SIZE_SCALE:
            value = int(round(value / 20.0))
        return max(MIN_SKIN_SIZE_SCALE, min(MAX_SKIN_SIZE_SCALE, value))

    def _adjust_oracle_size_from_hotkey(self, delta: int):
        """Adjust oracle size by one scale step and emit the existing size signal."""
        settings = load_settings_from_db()
        current_scale = self._normalize_oracle_scale(settings.get("sphere_size", DEFAULT_ORACLE_SIZE_PX))
        new_scale = max(MIN_SKIN_SIZE_SCALE, min(MAX_SKIN_SIZE_SCALE, current_scale + delta))
        if new_scale == current_scale:
            return
        # Persist immediately so size survives restart even if downstream signal handling
        # is interrupted. update_size() still performs the canonical resize + save path.
        try:
            settings['sphere_size'] = new_scale * 20
            save_settings_to_db(settings)
        except Exception as e:
            logger.warning("Failed to persist hotkey size change to %spx: %s", new_scale * 20, e)
        signal_manager.oracle_size_changed.emit(new_scale * 20)
        down_modifier, down_key = self._get_oracle_size_down_hotkey_combo()
        up_modifier, up_key = self._get_oracle_size_up_hotkey_combo()
        logger.info(
            "[HOTKEY] Oracle size changed via shortcuts down=%s+%s up=%s+%s: %s -> %s (%spx)",
            down_modifier,
            down_key,
            up_modifier,
            up_key,
            current_scale,
            new_scale,
            new_scale * 20,
        )

    def _on_global_oracle_size_down(self):
        """Shrink oracle one step via global keyboard shortcut."""
        self._adjust_oracle_size_from_hotkey(-1)

    def _on_global_oracle_size_up(self):
        """Grow oracle one step via global keyboard shortcut."""
        self._adjust_oracle_size_from_hotkey(1)

    def _is_recording_hotkey_enabled(self) -> bool:
        try:
            current_settings = load_settings_from_db()
            return bool(current_settings.get("recording_hotkey_enabled", True))
        except Exception:
            return bool(self.settings.get("recording_hotkey_enabled", True))

    def _get_recording_hotkey_combo(self):
        valid_modifiers = CHORD_MODIFIERS
        valid_keys = VALID_HOTKEY_KEYS
        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings

        modifier = str(current_settings.get("recording_hotkey_modifier", HOTKEY_DEFAULTS["recording_hotkey_modifier"])).strip().lower()
        key = str(current_settings.get("recording_hotkey_key", "") or "").strip().lower()
        if modifier not in valid_modifiers:
            modifier = HOTKEY_DEFAULTS["recording_hotkey_modifier"]
        if key and key not in valid_keys:
            key = HOTKEY_DEFAULTS["recording_hotkey_key"]
        return (modifier, key)

    def _get_dictation_hotkey_combo(self):
        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings
        if not current_settings.get("dictation_hotkey_enabled", False):
            return None
        modifier = str(current_settings.get("dictation_hotkey_modifier", HOTKEY_DEFAULTS["dictation_hotkey_modifier"])).strip().lower()
        key = str(current_settings.get("dictation_hotkey_key", "") or "").strip().lower()
        if modifier not in CHORD_MODIFIERS or (key and key not in VALID_HOTKEY_KEYS):
            return None
        if self._is_global_ptt_hotkey_enabled():
            ptt_combo = self._get_global_ptt_hotkey_combo()
            dict_mods = GlobalPttHotkeyListener._modifier_tokens(modifier)
            if dict_mods and dict_mods == ptt_combo:
                logging.warning("[HOTKEY] Dictation hotkey ignored because it overlaps Push-to-Talk: %s + %s", modifier, key)
                return None
        return (modifier, key)

    def _get_ticket_dictation_hotkey_combo(self):
        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings
        if not current_settings.get("ticket_dictation_hotkey_enabled", False):
            return None
        modifier = str(current_settings.get("ticket_dictation_hotkey_modifier", HOTKEY_DEFAULTS["ticket_dictation_hotkey_modifier"])).strip().lower()
        key = str(current_settings.get("ticket_dictation_hotkey_key", "") or "").strip().lower()
        if modifier not in CHORD_MODIFIERS or (key and key not in VALID_HOTKEY_KEYS):
            return None
        if self._is_global_ptt_hotkey_enabled():
            ptt_combo = self._get_global_ptt_hotkey_combo()
            ticket_mods = GlobalPttHotkeyListener._modifier_tokens(modifier)
            if ticket_mods and ticket_mods == ptt_combo:
                logging.warning("[HOTKEY] Ticket dictation hotkey ignored because it overlaps Push-to-Talk: %s + %s", modifier, key)
                return None
        dict_combo = self._get_dictation_hotkey_combo()
        if dict_combo:
            dict_modifier, dict_key = dict_combo
            if dict_modifier == modifier and dict_key == key:
                logging.warning("[HOTKEY] Ticket dictation hotkey ignored because it overlaps plain Dictation: %s + %s", modifier, key)
                return None
        return (modifier, key)

    def _on_dictation_hotkey_pressed(self):
        """Start dictation via hold-to-dictate hotkey.

        Fires the 'dictation' visual hook so the oracle shows the right
        animation while the user is speaking.
        """
        now = time.monotonic()
        last_release = float(getattr(self, "_last_dictation_hotkey_release_mono", 0.0) or 0.0)
        if now - last_release < _DICTATION_HOTKEY_REPRESS_DEBOUNCE_S:
            logging.info(
                "[ORACLE] Ignoring dictation press bounce %.0fms after release",
                (now - last_release) * 1000,
            )
            return
        if not self.is_listening:
            self._mark_voice_capture_blocked_not_listening()
            return
        self._dictation_hotkey_active = True
        self._hidden_dictation_processing = False
        self._dictation_started_from_hotkey = True
        self._dictation_started_from_hotkey_deadline = time.monotonic() + 3.0
        try:
            from distr.core.signals import signal_manager
            signal_manager.dictation_hotkey_pressed.emit()
        except Exception:
            pass
        self._dismiss_tts_player_for_capture("dictation_hotkey_press")
        if not getattr(self, "is_dictating", False):
            self.is_dictating = True
            self._update_dictation_menu_state()
        try:
            self._event_dispatcher.fire_hook("dictation", trigger="oracle:dictation_hotkey_press")
        except Exception as exc:
            logging.debug("[ORACLE] dictation hook fire failed: %s", exc)

    def _on_ticket_dictation_hotkey_pressed(self):
        now = time.monotonic()
        last_release = float(getattr(self, "_last_dictation_hotkey_release_mono", 0.0) or 0.0)
        if now - last_release < _DICTATION_HOTKEY_REPRESS_DEBOUNCE_S:
            logging.info(
                "[ORACLE] Ignoring ticket dictation press bounce %.0fms after release",
                (now - last_release) * 1000,
            )
            return
        if not self.is_listening:
            self._mark_voice_capture_blocked_not_listening()
            return
        self._dictation_hotkey_active = True
        self._hidden_dictation_processing = False
        self._dictation_started_from_hotkey = True
        self._dictation_started_from_hotkey_deadline = time.monotonic() + 3.0
        try:
            from distr.core.signals import signal_manager
            signal_manager.ticket_dictation_hotkey_pressed.emit()
        except Exception:
            pass
        self._dismiss_tts_player_for_capture("ticket_dictation_hotkey_press")
        if not getattr(self, "is_dictating", False):
            self.is_dictating = True
            self._update_dictation_menu_state()
        try:
            self._event_dispatcher.fire_hook("ticket_dictation", trigger="oracle:ticket_dictation_hotkey_press")
        except Exception as exc:
            logging.debug("[ORACLE] ticket dictation hook fire failed: %s", exc)

    def _on_dictation_hotkey_released(self):
        """Stop dictation via hold-to-dictate hotkey release.

        Reverts the visual hook and guarantees the oracle is NOT left in a
        suspended/glowing state regardless of what the animation system did.
        """
        # Revert the dictation hook first
        if not getattr(self, "_dictation_hotkey_active", False):
            logging.info("[ORACLE] Ignoring dictation release without active press")
            return
        self._last_dictation_hotkey_release_mono = time.monotonic()
        self._dictation_hotkey_active = False
        self._hidden_dictation_processing = False
        self._sync_hidden_voice_indicator()
        self._dictation_started_from_hotkey_deadline = time.monotonic() + 3.0
        if getattr(self, "is_dictating", False):
            self.is_dictating = False
            self._update_dictation_menu_state()
        try:
            self._event_dispatcher.revert_hook("dictation", trigger="oracle:dictation_hotkey_release")
        except Exception as exc:
            logging.debug("[ORACLE] dictation hook revert failed: %s", exc)

        try:
            self._reconcile_interaction_visual_state("dictation_hotkey_release")
        except Exception as exc:
            logging.debug("[ORACLE] dictation cleanup check failed: %s", exc)

        self.update()

        try:
            from distr.core.signals import signal_manager
            signal_manager.dictation_hotkey_released.emit()
        except Exception:
            pass
        self._maybe_prompt_enable_listening_on_release()

    def _on_ticket_dictation_hotkey_released(self):
        if not getattr(self, "_dictation_hotkey_active", False):
            logging.info("[ORACLE] Ignoring ticket dictation release without active press")
            return
        self._last_dictation_hotkey_release_mono = time.monotonic()
        self._dictation_hotkey_active = False
        self._hidden_dictation_processing = False
        self._sync_hidden_voice_indicator()
        self._dictation_started_from_hotkey_deadline = time.monotonic() + 3.0
        if getattr(self, "is_dictating", False):
            self.is_dictating = False
            self._update_dictation_menu_state()
        try:
            self._event_dispatcher.revert_hook("ticket_dictation", trigger="oracle:ticket_dictation_hotkey_release")
        except Exception as exc:
            logging.debug("[ORACLE] ticket dictation hook revert failed: %s", exc)
        try:
            self._reconcile_interaction_visual_state("ticket_dictation_hotkey_release")
        except Exception as exc:
            logging.debug("[ORACLE] ticket dictation cleanup check failed: %s", exc)
        self.update()
        try:
            from distr.core.signals import signal_manager
            signal_manager.ticket_dictation_hotkey_released.emit()
        except Exception:
            pass
        self._maybe_prompt_enable_listening_on_release()

    def _on_global_recording_toggle(self):
        """Toggle action recording from global hotkey (e.g., Command+Option+S)."""
        if not self._is_recording_hotkey_enabled():
            return

        if self._is_recording_active():
            self.stop_recording_action_handler()
            logger.info("[HOTKEY] Stopped recording via global recording hotkey")
            return

        self.start_recording_action()
        logger.info("[HOTKEY] Started recording via global recording hotkey")

    def _invalidate_hotkey_action_combos_cache(self) -> None:
        self._hotkey_action_combos_cache = None

    def _get_hotkey_action_combos(self) -> dict[str, tuple[str, str]]:
        cached = getattr(self, "_hotkey_action_combos_cache", None)
        if cached is not None:
            return cached

        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings

        combos = {
            "skin_prev": (
                str(current_settings.get("skin_nav_hotkey_previous_modifier", HOTKEY_DEFAULTS["skin_nav_hotkey_previous_modifier"])).strip().lower(),
                str(current_settings.get("skin_nav_hotkey_previous_key", HOTKEY_DEFAULTS["skin_nav_hotkey_previous_key"])).strip().lower(),
            ),
            "skin_next": (
                str(current_settings.get("skin_nav_hotkey_next_modifier", HOTKEY_DEFAULTS["skin_nav_hotkey_next_modifier"])).strip().lower(),
                str(current_settings.get("skin_nav_hotkey_next_key", HOTKEY_DEFAULTS["skin_nav_hotkey_next_key"])).strip().lower(),
            ),
            "open_chat": (
                str(current_settings.get("web_hotkey_chat_modifier", HOTKEY_DEFAULTS["web_hotkey_chat_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_chat_key", HOTKEY_DEFAULTS["web_hotkey_chat_key"])).strip().lower(),
            ),
            "open_projects": (
                str(current_settings.get("web_hotkey_projects_modifier", HOTKEY_DEFAULTS["web_hotkey_projects_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_projects_key", HOTKEY_DEFAULTS["web_hotkey_projects_key"])).strip().lower(),
            ),
            "open_actions": (
                str(current_settings.get("web_hotkey_actions_modifier", HOTKEY_DEFAULTS["web_hotkey_actions_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_actions_key", HOTKEY_DEFAULTS["web_hotkey_actions_key"])).strip().lower(),
            ),
            "open_snippets": (
                str(current_settings.get("web_hotkey_snippets_modifier", HOTKEY_DEFAULTS["web_hotkey_snippets_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_snippets_key", HOTKEY_DEFAULTS["web_hotkey_snippets_key"])).strip().lower(),
            ),
            "open_workflows": (
                str(current_settings.get("web_hotkey_workflows_modifier", HOTKEY_DEFAULTS["web_hotkey_workflows_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_workflows_key", HOTKEY_DEFAULTS["web_hotkey_workflows_key"])).strip().lower(),
            ),
            "open_automations": (
                str(current_settings.get("web_hotkey_automations_modifier", HOTKEY_DEFAULTS["web_hotkey_automations_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_automations_key", HOTKEY_DEFAULTS["web_hotkey_automations_key"])).strip().lower(),
            ),
            "open_ticket_board": (
                str(current_settings.get("web_hotkey_ticket_board_modifier", HOTKEY_DEFAULTS["web_hotkey_ticket_board_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_ticket_board_key", HOTKEY_DEFAULTS["web_hotkey_ticket_board_key"])).strip().lower(),
            ),
            "open_preferences": (
                str(current_settings.get("web_hotkey_preferences_modifier", HOTKEY_DEFAULTS["web_hotkey_preferences_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_preferences_key", HOTKEY_DEFAULTS["web_hotkey_preferences_key"])).strip().lower(),
            ),
        }
        skin_select_modifier = str(current_settings.get("skin_select_hotkey_modifier", HOTKEY_DEFAULTS["skin_select_hotkey_modifier"])).strip().lower()
        for idx in range(1, 10):
            combos[f"skin_select_{idx}"] = (skin_select_modifier, str(idx))
        try:
            from distr.core.db import Snippet

            with get_session() as session:
                snippets = (
                    session.query(Snippet.id, Snippet.remote_hotkey)
                    .filter(Snippet.remote_hotkey.isnot(None))
                    .filter(Snippet.remote_hotkey != "")
                    .all()
                )
            for snippet_id, remote_hotkey in snippets:
                combo = self._snippet_remote_hotkey_to_global_combo(remote_hotkey)
                if combo:
                    combos[f"paste_snippet_{snippet_id}"] = combo
        except Exception as exc:
            logger.debug("[HOTKEY] Failed to load snippet hotkeys: %s", exc)
        self._hotkey_action_combos_cache = combos
        return combos

    @staticmethod
    def _snippet_remote_hotkey_to_global_combo(remote_hotkey: str | None) -> tuple[str, str] | None:
        from distr.core.hotkeys import parse_remote_hotkey

        combo = parse_remote_hotkey(remote_hotkey)
        if not combo:
            return None
        modifier, key = combo
        # Snippet storage uses short arrow names; the global listener emits *_arrow.
        key_aliases = {
            "left": "left_arrow",
            "right": "right_arrow",
            "up": "up_arrow",
            "down": "down_arrow",
            "esc": "escape",
        }
        return (modifier, key_aliases.get(str(key or "").strip().lower(), str(key or "").strip().lower()))

    def _get_skin_shortcut_order(self) -> list[str]:
        return [folder for folder, _ in get_available_skins_for_menu(AVATARS_DIR)]

    def _cycle_avatar_skin(self, delta: int):
        order = self._get_skin_shortcut_order()
        avatars = [name for name in order if name != "oracle"]
        if not avatars:
            return
        current = str(self._skin_folder or "").strip().lower()
        if current not in avatars:
            target = avatars[0]
        else:
            idx = avatars.index(current)
            target = avatars[(idx + delta) % len(avatars)]
        from distr.core.services.settings_service import update_oracle_skin
        update_oracle_skin(target)

    def _select_skin_by_shortcut_index(self, index: int):
        order = self._get_skin_shortcut_order()
        if index < 1 or index > len(order):
            return
        target = order[index - 1]
        from distr.core.services.settings_service import update_oracle_skin
        update_oracle_skin(target)

    def _on_global_hotkey_action(self, action_name: str):
        if action_name == "skin_prev":
            if self._skin_folder == "oracle":
                self.cycle_oracle_previous()
            else:
                self._cycle_avatar_skin(-1)
            return
        if action_name == "skin_next":
            if self._skin_folder == "oracle":
                self.cycle_oracle()
            else:
                self._cycle_avatar_skin(1)
            return
        if action_name.startswith("skin_select_"):
            try:
                index = int(action_name.rsplit("_", 1)[-1])
            except Exception:
                index = 0
            if index > 0:
                self._select_skin_by_shortcut_index(index)
            return
        if action_name == "open_chat":
            self._open_web_url("/agents/")
            return
        if action_name == "open_projects":
            self._open_web_url("/projects/")
            return
        if action_name == "open_actions":
            self._open_web_url("/actions/")
            return
        if action_name == "open_snippets":
            self._open_web_url("/skills/")
            return
        if action_name == "open_workflows":
            self._open_web_url("/workflows/")
            return
        if action_name == "open_automations":
            self._open_web_url("/development/automations/")
            return
        if action_name == "open_ticket_board":
            self._open_web_url("/tickets/")
            return
        if action_name == "open_preferences":
            self._open_web_url("/settings")
            return
        if action_name.startswith("paste_snippet_"):
            try:
                snippet_id = int(action_name.rsplit("_", 1)[-1])
            except Exception:
                logger.warning("[HOTKEY] Invalid snippet action name: %s", action_name)
                return
            self._paste_snippet_by_hotkey(snippet_id)

    def _paste_snippet_by_hotkey(self, snippet_id: int, *, restore_focus: bool = False) -> None:
        try:
            from distr.core.db import Snippet
            from distr.core.agent.tools.clipboard.clipboard_actions import set_clipboard_content
            from distr.core.actions.desktop import (
                activate_app,
                get_remembered_external_frontmost_app,
            )

            with get_session() as session:
                snippet = session.query(Snippet).filter(Snippet.id == snippet_id).first()
                text = (snippet.description or "") if snippet else ""
            if not text:
                logger.warning("[HOTKEY] Snippet %s is empty or missing; nothing to paste", snippet_id)
                return
            if not set_clipboard_content(text):
                logger.warning("[HOTKEY] Failed to write snippet %s to clipboard", snippet_id)
                return
            if restore_focus:
                target_app = get_remembered_external_frontmost_app()
                if target_app:
                    activate_app(target_app)
                    time.sleep(0.18)
            import pyautogui

            modifier = "command" if platform.system() == "Darwin" else "ctrl"
            time.sleep(0.08)
            pyautogui.hotkey(modifier, "v")
            logger.info(
                "[HOTKEY] Pasted snippet %s via %s",
                snippet_id,
                "tray menu" if restore_focus else "global hotkey",
            )
        except Exception as exc:
            logger.warning("[HOTKEY] Failed to paste snippet %s: %s", snippet_id, exc, exc_info=True)


    def on_move_event(self, event):
        super().moveEvent(event)
        # When oracle moves, position the player window directly (we know our position)
        if hasattr(self, 'player_window') and self.player_window:
            self.position_player_window()
    
    def position_player_window(self, animate=False):
        """Position the player window relative to this oracle window"""
        try:
            if not hasattr(self, 'player_window') or not self.player_window:
                return

            if not self.isVisible():
                return

            # CRITICAL: Always use total_size for dimensions - it's calculated from settings and always accurate
            # The window geometry might not be accurate on initial load
            # Defensive programming: check if total_size is properly initialized
            if not hasattr(self, 'total_size'):
                logger.debug("[Oracle] Cannot position player - total_size attribute missing")
                return

            # Check if total_size is a valid integer
            if not isinstance(self.total_size, int) or self.total_size <= 0:
                logger.debug(f"[Oracle] Cannot position player - total_size is invalid: {self.total_size} (type: {type(self.total_size)})")
                return

            # Ensure window is properly sized before positioning
            current_size = self.size()
            if current_size.width() != self.total_size or current_size.height() != self.total_size:
                logger.debug(f"[Oracle] Window size incorrect ({current_size.width()}x{current_size.height()}), setting to total_size: {self.total_size}")
                self.setFixedSize(self.total_size, self.total_size)

            oracle_width = self.total_size
            oracle_height = self.total_size

            # Use the rendered avatar width, including the skin's padding.
            try:
                from distr.gui.player import pill_scale_for_avatar

                if not hasattr(self, "_voice_player_prefs") or not self._voice_player_prefs:
                    try:
                        from distr.core.settings import load_settings_from_db

                        stored = load_settings_from_db()
                    except Exception:
                        stored = self.settings or {}
                    self._voice_player_prefs = {
                        "proportion": float(stored.get("voice_player_proportion") or DEFAULT_PLAYER_PROPORTION),
                        "px": int(stored.get("voice_player_px", DEFAULT_PLAYER_WIDTH_PX) or 0),
                        "locked": bool(stored.get("voice_player_locked", DEFAULT_PLAYER_LOCKED)),
                    }
                prefs = self._voice_player_prefs
                target_scale = pill_scale_for_avatar(
                    oracle_width,
                    prefs["proportion"],
                    prefs["locked"],
                    prefs["px"],
                )
            except Exception:
                target_scale = 1.0
            self.player_window.set_ui_scale(target_scale)

            # Get global position of Oracle content top-left - most accurate method
            # mapToGlobal(QPoint(0,0)) returns the screen coordinate of the client area top-left
            try:
                oracle_global_pos = self.mapToGlobal(QtCore.QPoint(0, 0))
                oracle_x = oracle_global_pos.x()
                oracle_y = oracle_global_pos.y()
            except Exception as e:
                logger.error(f"[Oracle] Error getting global position: {e}")
                # Fallback to pos()
                oracle_pos = self.pos()
                oracle_x = oracle_pos.x()
                oracle_y = oracle_pos.y()

            # Calculate center from position and total_size (always accurate)
            oracle_center_y = oracle_y + (oracle_height / 2.0)
            oracle_center = QtCore.QPoint(oracle_x + oracle_width // 2, int(oracle_center_y))

            logger.debug(f"[Oracle] Positioning player: oracle at ({oracle_x}, {oracle_y}), size {oracle_width}x{oracle_height}, center_y={oracle_center_y}")

            # Size comes from the pill itself, which scaled with the avatar.
            player_width = self.player_window.width()
            player_height = self.player_window.height()
            # Sits close to the avatar: 8 px at the reference size, scaling with
            # the pill rather than sitting a thumb's width away.
            gap = max(4, int(round(8 * (player_width / 300.0))))

            # Get the screen that contains the oracle window
            screen = QApplication.screenAt(oracle_center)
            if not screen:
                screen = QApplication.primaryScreen()

            screen_geo = screen.geometry()

            # Calculate player position: to the right of oracle, vertically centered
            oracle_right = oracle_x + oracle_width
            x = oracle_right + gap

            # Position player vertically centered on oracle
            y = int(oracle_center_y - (player_height / 2.0))

            # If it would go off screen, position to the left instead
            if x + player_width > screen_geo.right():
                x = oracle_x - player_width - gap

            # Ensure within screen bounds
            x = max(screen_geo.left(), min(x, screen_geo.right() - player_width))
            y = max(screen_geo.top(), min(y, screen_geo.bottom() - player_height))

            # Position and size the player window (while it's hidden)
            # using setGeometry is more robust than move() for initial placement
            if animate and self.player_window.isVisible():
                if hasattr(self, 'player_pos_anim'):
                    self.player_pos_anim.stop()

                self.player_pos_anim = QPropertyAnimation(self.player_window, b"pos")
                self.player_pos_anim.setDuration(200)
                self.player_pos_anim.setStartValue(self.player_window.pos())
                self.player_pos_anim.setEndValue(QtCore.QPoint(x, y))
                self.player_pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                self.player_pos_anim.start()
            else:
                self.player_window.setGeometry(x, y, player_width, player_height)

            logger.debug(
                "[Oracle] Positioned player at (%s, %s) size %sx%s | oracle %sx%s at (%s, %s)",
                x, y, player_width, player_height, oracle_width, oracle_height, oracle_x, oracle_y,
            )

        except Exception as e:
            logger.error(f"[Oracle] Error in position_player_window: {e}")
            import traceback
            traceback.print_exc()
            # Continue silently - this is not a critical error

    def show_about_window(self):
        """Show the About window if EULA is accepted"""
        # Check if EULA is accepted
        if not self._check_eula_accepted():
            return
        
        # Position the about window relative to the oracle window
        self.about_window.center_on_screen(self)
        self.about_window.show()
        self.about_window.raise_()
        self.about_window.activateWindow()


    def show_settings_web(self, _retry_count=0, _max_retries=6):
        """Open the web-based settings page in the default browser"""
        try:
            from distr.gui.web.server import get_unified_server
            import webbrowser

            unified_server = get_unified_server()
            if unified_server and unified_server.is_ready():
                settings_url = unified_server.get_settings_url()
                webbrowser.open(settings_url)
                logger.info(f"Opened web settings at {settings_url}")
            else:
                if _retry_count < _max_retries:
                    if _retry_count == 0:
                        logger.info("Unified server not ready yet; retrying settings open...")
                    QTimer.singleShot(
                        500,
                        lambda: self.show_settings_web(_retry_count=_retry_count + 1, _max_retries=_max_retries),
                    )
                    return
                logger.warning("Unified server is not ready, cannot open web settings")
                from PyQt6.QtWidgets import QMessageBox
                QMessageBox.warning(
                    self,
                    "Server Not Ready",
                    "The web server is still starting. Please try again in a moment.",
                    QMessageBox.StandardButton.Ok
                )
        except Exception as e:
            logger.error(f"Failed to open web settings: {e}", exc_info=True)

    def _open_web_url(self, path, _retry_count=0, _max_retries=6):
        """Open a path on the unified web server in the default browser."""
        try:
            from distr.gui.web.server import get_unified_server
            import webbrowser
            unified_server = get_unified_server()
            if unified_server and unified_server.is_ready():
                url = f"{unified_server.get_url()}{path}" if path.startswith("/") else f"{unified_server.get_url()}/{path}"
                webbrowser.open(url)
                logger.info("Opened unified web page: %s", path.split('#', 1)[0].split('?', 1)[0])
            else:
                if _retry_count < _max_retries:
                    if _retry_count == 0:
                        logger.info("Unified server not ready yet; retrying local page open")
                    QTimer.singleShot(
                        500,
                        lambda: self._open_web_url(path, _retry_count=_retry_count + 1, _max_retries=_max_retries),
                    )
                    return
                logger.warning("Unified server is not ready, cannot open web URL")
                from PyQt6.QtWidgets import QMessageBox
                QMessageBox.warning(
                    self,
                    "Server Not Ready",
                    "The web server is still starting. Please try again in a moment.",
                    QMessageBox.StandardButton.Ok
                )
        except Exception as e:
            logger.error(f"Failed to open web URL: {e}", exc_info=True)

    def show_oracle(self):
        self.oracle_visible = True
        self.settings['oracle_visible'] = True
        save_settings_to_db({'oracle_visible': True})
        self._hidden_voice_indicator.set_oracle_hidden(False)
        logger.debug(f"Oracle shown. self.isVisible(): {self.isVisible()}, oracle_visible: {self.oracle_visible}")
        QTimer.singleShot(0, self.show)
        QTimer.singleShot(0, self.gif_label.show)
        QTimer.singleShot(50, self.raise_)
        if platform.system() == 'Darwin':
            QTimer.singleShot(100, self._ensure_macos_on_top)
        # Position player window after oracle is shown and settled
        QTimer.singleShot(500, self._position_player_after_show)

    def showEvent(self, event):
        """Keep cursor feedback mutually exclusive with the visible Oracle."""
        super().showEvent(event)
        self._suppress_hidden_voice_indicator()

    def _suppress_hidden_voice_indicator(self) -> None:
        """Hide cursor feedback whenever the Oracle is actually visible."""
        self._hidden_voice_indicator.set_oracle_hidden(False)
        self._hidden_voice_indicator.set_state(None)

    def _ensure_macos_on_top(self):
        """Use NSWindow API to force floating window level on macOS."""
        try:
            from AppKit import NSApp
            win_id = int(self.winId())
            for ns_window in NSApp.windows():
                if ns_window.windowNumber() == win_id:
                    # NSFloatingWindowLevel = 3 (CGWindowLevelForKey kCGFloatingWindowLevelKey)
                    ns_window.setLevel_(3)
                    break
        except Exception:
            # Fallback to Qt raise
            self.raise_()
    
    def _position_player_after_show(self):
        """Position player window after oracle has been shown and settled"""
        try:
            if self.isVisible() and hasattr(self, 'player_window') and self.player_window:
                # CRITICAL: Ensure window is properly sized before positioning
                # Force the window to use total_size if it's not already set
                if hasattr(self, 'total_size') and isinstance(self.total_size, int) and self.total_size > 0:
                    current_size = self.size()
                    if current_size.width() != self.total_size or current_size.height() != self.total_size:
                        logger.debug(f"[Oracle] Window size incorrect ({current_size.width()}x{current_size.height()}), setting to total_size: {self.total_size}")
                        self.setFixedSize(self.total_size, self.total_size)
                        QApplication.processEvents()
                else:
                    logger.debug(f"[Oracle] Cannot position player - total_size is invalid: {getattr(self, 'total_size', 'missing')}")
                    return

                # Force update to ensure geometry is accurate
                self.update()
                QApplication.processEvents()
                self.repaint()
                QApplication.processEvents()
                # Wait a bit more for geometry to settle
                QTimer.singleShot(100, lambda: self.position_player_window())
            QTimer.singleShot(10, self.update)
            QTimer.singleShot(20, self.update_menu)
        except Exception as e:
            logger.error(f"[Oracle] Error in _position_player_after_show: {e}")
            import traceback
            traceback.print_exc()

    def hide_oracle(self):
        self.oracle_visible = False
        self.settings['oracle_visible'] = False
        save_settings_to_db({'oracle_visible': False})
        logger.debug(f"Oracle hidden. self.isVisible(): {self.isVisible()}, oracle_visible: {self.oracle_visible}")
        if hasattr(self, '_chat_bubble'):
            self._chat_bubble.hide_bubble()
        if hasattr(self, 'player_window') and self.player_window:
            if hasattr(self.player_window, 'hide_window_immediate'):
                self.player_window.hide_window_immediate()
            else:
                self.player_window.hide()
        def _hide_and_sync_indicator():
            self.hide()
            self._hidden_voice_indicator.set_oracle_hidden(True)
            self._sync_hidden_voice_indicator()

        QTimer.singleShot(0, _hide_and_sync_indicator)
        QTimer.singleShot(10, self.update_menu)

    def set_hidden_tts_active(self, active: bool) -> None:
        """Track audible speech without reopening a hidden Oracle."""
        self._hidden_tts_active = active
        self._sync_hidden_voice_indicator()

    def _effective_glow_response(self, response):
        """Pick which glow to apply for the visible hook.

        The hands-free glow is a mode indicator, so a non-glowing hook
        (thinking, tts_response, talking) must not stop it — that caused the
        breathing animation to restart on every TTS start. A hook with its own
        glow (ptt_active, dictation, file_drop) still wins.
        """
        if response is not None and response.glow:
            return response
        if not bool(getattr(self, "is_hands_free", False)):
            return response
        get_response = getattr(self._event_dispatcher, "get_event_response", None)
        if callable(get_response):
            ambient = get_response("hands_free_listening")
            if ambient is not None and ambient.glow:
                return ambient
        return response

    def _apply_ambient_hands_free_glow(self) -> None:
        """Keep the continuous-mode indicator glowing whenever hands-free is on.

        The hands-free glow is a *mode* indicator, not a speech indicator. A
        hook whose response has glow disabled (thinking, tts_response, talking)
        must not switch it off. Only a hook that carries its own glow
        (ptt_active, dictation, file_drop_success, ...) may take over while it
        is visible; the continuous-mode glow resumes when it ends.
        """
        glow_engine = getattr(self, "_glow_engine", None)
        get_response = getattr(self._event_dispatcher, "get_event_response", None)
        if glow_engine is None or not callable(get_response):
            return
        if not bool(getattr(self, "is_hands_free", False)):
            return
        hands_free = get_response("hands_free_listening")
        if hands_free is None or not hands_free.glow:
            return
        visible = self._event_dispatcher.get_current_hook()
        if visible != "hands_free_listening":
            visible_response = get_response(visible)
            if visible_response is not None and visible_response.glow:
                # Another indicator (PTT, dictation, file drop) owns the glow now.
                return
        glow_engine.apply(hands_free)

    def _refresh_visible_glow(self) -> None:
        """Re-apply the visible hook's glow, or clear it when the hook has none.

        Called after a hands-free mode change so a glow left by the previous
        mode cannot stick when the newly visible hook has no glow of its own.
        """
        glow_engine = getattr(self, "_glow_engine", None)
        get_response = getattr(self._event_dispatcher, "get_event_response", None)
        if glow_engine is None or not callable(get_response):
            return
        current = self._event_dispatcher.get_current_hook()
        response = get_response(current)
        if response is not None and response.glow:
            glow_engine.apply(response)
            self._apply_ambient_hands_free_glow()
        else:
            glow_engine.stop()

    def _sync_hidden_voice_indicator(self, hook: str | None = None) -> None:
        """Show voice feedback beside the pointer only while the Oracle is hidden."""
        if self.oracle_visible or self.isVisible():
            self._suppress_hidden_voice_indicator()
            return

        current_hook = hook or self._event_dispatcher.get_current_hook()
        if (
            current_hook in {"dictation", "ticket_dictation"}
            and bool(getattr(self, "_dictation_hotkey_active", False))
        ):
            state = "dictating"
        elif current_hook == "hands_free_listening":
            state = "hands_free"
        elif current_hook == "ptt_active":
            state = "listening"
        elif bool(getattr(self, "_hidden_dictation_processing", False)):
            state = "loading"
        elif self._hidden_tts_active:
            state = "speaking"
        elif current_hook == "thinking":
            state = "thinking"
        else:
            state = "idle"
        self._hidden_voice_indicator.set_state(state)

    # Standard window size for settings/about dialogs
    STANDARD_WINDOW_WIDTH = 1000
    STANDARD_WINDOW_HEIGHT = 600
    

    def handle_new_chat(self):
        """Start a conversation and open it in Agents."""
        # Check if EULA is accepted
        if not self._check_eula_accepted():
            return
        
        # Send interruption signal to stop TTS/LLM before creating new chat
        # Use interrupt_tts instead of push_to_talk to avoid interfering with STT
        # This interrupts only TTS/LLM, not STT, so STT can continue after chat is created
        try:
            logger.info("Oracle: New chat requested - interrupting TTS/LLM before creating new chat")
            signal_manager.interrupt_tts.emit()
        except Exception as e:
            logger.error(f"Error emitting interrupt_tts signal: {e}")
        
        # Start the conversation in Agents.
        # Development threads are created only by Development actions.
        try:
            if self.chat_manager:
                new_chat_id = self.chat_manager.create_chat("New conversation", is_new=True)
                self._open_web_url(f"/agents/?id={int(new_chat_id)}")
                logger.info("Oracle: Created chat %s and opened Agents", new_chat_id)
            else:
                logger.warning("Oracle: Cannot create new chat - chat_manager not available")
        except Exception as e:
            logger.error(f"Oracle: Error creating new chat: {e}", exc_info=True)
    

    def show_chat_window(self, center_on_screen=False):
        """Open Agents in the browser."""
        if self._check_eula_accepted():
            self._open_web_url("/agents/")

    def _has_unsubmitted_new_chat(self):
        """Check if there's a new chat that hasn't been submitted yet (no messages)"""
        try:
            session = get_session()
            try:
                # Find any chat that is_new=True and has no content
                unsubmitted_chat = session.query(Chat).filter(
                    Chat.is_new == True,
                    Chat.parent_id.is_(None)
                ).first()
                
                if unsubmitted_chat:
                    # Check if it has any content (filter out hidden children)
                    visible_children = [c for c in (unsubmitted_chat.children or []) if not (hasattr(c, 'is_hidden') and c.is_hidden)] if unsubmitted_chat.children else []
                    has_content = bool(
                        (unsubmitted_chat.input and unsubmitted_chat.input.strip()) or
                        (unsubmitted_chat.response and unsubmitted_chat.response.strip()) or
                        len(visible_children) > 0
                    )
                    # Return True if it's new and has no content
                    return not has_content
                return False
            finally:
                session.close()
        except Exception as e:
            logger.error(f"Error checking for unsubmitted new chat: {e}")
            return False

    # Add this new method
    def closeEvent(self, event):
        if self.settings.get('restore_position'):
            self.save_current_position()
        event.accept()

    @pyqtProperty(QtGui.QColor)
    def shadow_color(self):
        return self._shadow_color

    @shadow_color.setter
    def shadow_color(self, color):
        self._shadow_color = color
        self.update()




    


    def reset_color_animation(self):
        """Reset glow to off state immediately."""
        self.animation_group.stop()
        self._glow_engine.stop()
        self._shadow_color = QtGui.QColor(0, 0, 0, 0)
        self.update()


    
    def _trigger_drop_success_glow(self):
        """Trigger file drop success visual via skin system."""
        self._event_dispatcher.fire_hook("file_drop_success", trigger="oracle:file_drop_success")
        QTimer.singleShot(4000, self._finish_drop_success_glow)

    def _finish_drop_success_glow(self):
        """End temporary file-drop hook and clear any lingering drop glow."""
        was_drop_hook = self._event_dispatcher.get_current_hook() == "file_drop_success"
        self._event_dispatcher.revert_hook(
            "file_drop_success",
            trigger="oracle:file_drop_success_timer",
        )
        if was_drop_hook:
            return

        # fade/breathing styles loop forever; if another hook preempted file_drop_success
        # without turning glow off, the white drop ring would otherwise stick.
        current_hook = self._event_dispatcher.get_current_hook()
        response = self._event_dispatcher.get_event_response(current_hook)
        if response is None or not response.glow:
            self._glow_engine.stop()
            self._shadow_color = QtGui.QColor(0, 0, 0, 0)
            self.update()

    

    def check_screen_changes(self):
        """Handle screen configuration changes"""        
        new_hash = get_screens_hash()
        if new_hash != self.current_screens_hash:
            logger = logging.getLogger(__name__)
            logger.info("\n=== Screen Configuration Changed ===")
            logger.info(f"Old hash: {self.current_screens_hash}")
            logger.info(f"New hash: {new_hash}")
            
            # Update screen info cache immediately when hardware changes are detected
            try:
                app = QtWidgets.QApplication.instance()
                if app and hasattr(app, '_update_screen_info_cache'):
                    logger.info("Updating screen info cache due to hardware change")
                    app._update_screen_info_cache()
                else:
                    # Fallback: update cache directly
                    from distr.core.screen_utils import get_all_screens_info, update_screen_info_cache
                    screen_info_list = get_all_screens_info()
                    update_screen_info_cache(screen_info_list)
                    logger.debug(f"Updated screen info cache directly with {len(screen_info_list)} screen(s)")
            except Exception as e:
                logger.error(f"Error updating screen info cache: {e}", exc_info=True)
                        
            # Update hash after saving position
            self.current_screens_hash = new_hash
                
            with get_session() as session:
                position = session.query(ScreenPosition).filter_by(
                    screens_id=self.current_screens_hash,
                ).first()
                                        
                if position:
                    logger.info(f"Restoring oracle position: ({position.pos_x}, {position.pos_y})")
                    saved_x, saved_y = int(position.pos_x), int(position.pos_y)
                    from PyQt6.QtCore import QTimer
                    QTimer.singleShot(0, lambda: self.move(saved_x, saved_y))
                    
                    # Update cache again after moving to ensure current screen is correct
                    try:
                        app = QtWidgets.QApplication.instance()
                        if app and hasattr(app, '_update_screen_info_cache'):
                            app._update_screen_info_cache()
                    except Exception as e:
                        logger.debug(f"Error updating cache after move: {e}")


        
    def reload_settings(self):
        self.settings = load_settings_from_db()


    def save_current_position(self):
        """Save the current window position"""
        # Don't save position during exit
        if hasattr(self, 'is_exiting') and self.is_exiting:
            return
            
        pos = self.pos()
        current_screen = QApplication.screenAt(pos + QPoint(self.total_size // 2, self.total_size // 2))
        
        if not current_screen:
            logger.debug("Could not determine current screen")
            return
        
        screens_id = get_screens_hash()
                
        with get_session() as session:
            # Only look for screens_id since it's the primary key
            position = session.query(ScreenPosition).filter_by(screens_id=screens_id).first()
            
            if position:
                # Update existing record
                position.screen_name = current_screen.name()
                position.pos_x = pos.x() 
                position.pos_y = pos.y() 
            else:
                # Create new record
                position = ScreenPosition(
                    screens_id=screens_id,
                    screen_name=current_screen.name(),
                    pos_x=pos.x(),
                    pos_y=pos.y()
                )
                session.add(position)
            
            try:
                session.commit()
                logger.debug(f"Saved position for {current_screen.name()} in configuration {screens_id}")
            except Exception as e:
                session.rollback()
                logger.error(f"Failed to save position: {e}")
                raise


    def restore_screen_position(self):
        """Restore the window position from saved settings"""
        logger.debug("\n=== Starting position restoration ===")
        screens_id = get_screens_hash()

        with get_session() as session:
            position = session.query(ScreenPosition).filter_by(screens_id=screens_id).first()

            if position:
                saved_x = int(position.pos_x)
                saved_y = int(position.pos_y)
                logger.debug(f"Found saved position for {position.screen_name}: ({saved_x}, {saved_y})")
                # Defer the move until after the window is fully shown so Qt doesn't
                # apply availableGeometry constraints that shift the position by the
                # menu bar height (~20-24px on macOS).
                from PyQt6.QtCore import QTimer
                QTimer.singleShot(0, lambda: self.move(saved_x, saved_y))
            else:
                logger.debug("No saved position found")
                self.set_default_position()


    def set_default_position(self, screen=None):
        """Set the default position on the specified screen or primary screen"""
        if not screen:
            screen = QApplication.primaryScreen()
        
        screen_geo = screen.geometry()
        # Position at bottom left
        x = screen_geo.left() + 20
        y = screen_geo.bottom() - self.total_size - 20
        self.move(x, y)

    def mouseDoubleClickEvent(self, event):
        """Handle double click behavior based on hands-free mode"""
        if event.button() == Qt.MouseButton.LeftButton:
            if not self.is_hands_free:
                # When hands-free is OFF, double-click enables drag mode
                logging.info("[ORACLE] Double-click detected - resetting border color (non-hands-free)")
                # Reset border colors immediately on double-click
                self._apply_immediate_release_visual()
                self.dragging = True
                self.offset = event.position().toPoint()
            else:
                # When hands-free is ON, double-click opens chat window
                # Don't reset glow - keep the animation running
                logging.info("[ORACLE] Double-click detected - opening chat window (hands-free mode, keeping glow)")
                if self._check_eula_accepted():
                    self.show_chat_window(center_on_screen=True)
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def update_chat_id_menu(self, chat_id):
        """Update Oracle menu with chat info"""
        if self._updating_menu:
            return

        try:
            self._updating_menu = True
            logger.debug(f"Oracle: Updating menu with chat ID: {chat_id}")
            self._update_chat_id_display(chat_id)
            if self.menu:
                self.menu.update()
            if self.tray_icon and self.tray_icon.contextMenu():
                self.tray_icon.contextMenu().update()
        finally:
            self._updating_menu = False

    def handle_position_change(self, position):
        """Handle position changes from settings window"""
        if position == "Custom":
            return  # Don't change position for custom

        screen = QApplication.primaryScreen()
        screen_geo = screen.geometry()
        window_size = self.size()

        positions = {
            "Top Left": (screen_geo.left(), screen_geo.top()),
            "Top Right": (screen_geo.right() - window_size.width(), screen_geo.top()),
            "Middle Left": (screen_geo.left(), screen_geo.center().y() - window_size.height() // 2),
            "Middle Right": (screen_geo.right() - window_size.width(), screen_geo.center().y() - window_size.height() // 2),
            "Bottom Left": (screen_geo.left(), screen_geo.bottom() - window_size.height()),
            "Bottom Right": (screen_geo.right() - window_size.width(), screen_geo.bottom() - window_size.height())
        }

        if position in positions:
            x, y = positions[position]
            self.move(x, y)
            if self.settings.get('restore_position'):
                self.save_current_position()

    def update_size(self, new_size):
        """Update the oracle size while maintaining proportions"""
        self.content_size = new_size
        self._apply_skin_geometry()

        # Reload the current animation at the new size so frames rescale
        if self._skin_config:
            current_hook = self._event_dispatcher.get_current_hook() or "idle"
            response = self._skin_config.events.get(current_hook) or self._skin_config.events.get("idle")
            if response:
                self._play_animation(response)

        # Force a repaint
        self.update()

        # Save the new size to settings and per-skin store
        settings = load_settings_from_db()
        settings['sphere_size'] = new_size
        save_settings_to_db(settings)
        try:
            from distr.core.db.skin_sizes import set_skin_size
            if self._skin_folder:
                set_skin_size(self._skin_folder, new_size)
        except Exception:
            pass
        logging.debug(f"Updated oracle size to: {new_size}px")

        # Reposition player window
        self.position_player_window(animate=True)

    def _check_eula_accepted(self):
        """Check if EULA is accepted and show EULA window if not"""
        settings = load_settings_from_db()
        eula_accepted = settings.get('accepted_eula', False)
        
        if not eula_accepted:
            # Show a message to the user about accepting EULA
            QtWidgets.QMessageBox.information(
                self,
                "EULA Acceptance Required",
                "You need to accept the End User License Agreement to use this feature.\n\nOpening EULA window.",
                QtWidgets.QMessageBox.StandardButton.Ok
            )
            
            # Show EULA window
            if self.eula_window:
                self.eula_window.show()
                self.eula_window.raise_()
                self.eula_window.activateWindow()
            return False
            
        return True
    
    def on_dictation_started(self):
        """Handle dictation started signal"""
        hotkey_started = bool(getattr(self, "_dictation_started_from_hotkey", False))
        hotkey_active = bool(getattr(self, "_dictation_hotkey_active", False))
        hotkey_deadline = float(getattr(self, "_dictation_started_from_hotkey_deadline", 0.0) or 0.0)
        if hotkey_started and (hotkey_active or time.monotonic() <= hotkey_deadline):
            self._dictation_started_from_hotkey = False
            logging.debug("[ORACLE] Dictation started signal ignored — hotkey path already handled visual state")
            return
        self._dictation_started_from_hotkey = False
        if getattr(self, "is_dictating", False):
            logging.debug("[ORACLE] Dictation started signal ignored — already dictating")
            return
        logging.info("[ORACLE] Dictation started")
        self.is_dictating = True
        self._update_dictation_menu_state()
        
        # Skin system handles the visual (yellow glow for oracle, working.webm for avatars)
        self._event_dispatcher.fire_hook("dictation", trigger="oracle:dictation_started")

    def _on_hands_free_mode_changed(self, enabled: bool):
        """Handle hands-free mode changed signal (from agent during dictation)"""
        if enabled:
            if not self.is_hands_free:
                self.enable_hands_free(notify_agent=False)
        else:
            if self.is_hands_free:
                self.disable_hands_free(
                    persist=not self.is_dictating,
                    notify_agent=False,
                )
    
    def on_dictation_stopped(self):
        """Handle dictation stopped signal"""
        logging.info("[ORACLE] Dictation stopped")
        self.is_dictating = False
        self._update_dictation_menu_state()
        
        # Skin system reverts to previous state
        self._event_dispatcher.revert_hook("dictation", trigger="oracle:dictation_stopped")
        if self._event_dispatcher.get_current_hook() == "ptt_active":
            logging.warning("[ORACLE] stale ptt_active after dictation stopped — deactivating")
            self._event_dispatcher.revert_hook("ptt_active", trigger="oracle:dictation_stopped_stale_ptt")

        self._reconcile_interaction_visual_state("dictation_stopped")

    def on_dictation_processing_started(self):
        """Show loading only while a large dictated block is being pasted."""
        self._hidden_dictation_processing = True
        self._sync_hidden_voice_indicator()

    def on_dictation_processing_finished(self):
        """Return a hidden Oracle indicator to its current resting state after insertion."""
        self._hidden_dictation_processing = False
        self._sync_hidden_voice_indicator()
    
    def stop_dictating(self):
        """Stop dictation from menu"""
        if self.is_dictating:
            # Send command to agent to stop dictation
            # The agent will process this and emit dictation_stopped event
            app = QtWidgets.QApplication.instance()
            if hasattr(app, '_send_command_to_agent'):
                app._send_command_to_agent('stop_dictation', {})
                logging.info("[ORACLE] Stop dictating command sent to agent")
            else:
                # Fallback: emit signal directly (less reliable)
                signal_manager.dictation_stopped.emit()
                logging.info("[ORACLE] Stop dictating requested from menu (fallback)")
    
    def _update_dictation_menu_state(self):
        """Update the dictation menu items based on current dictation state"""
        def _apply():
            if hasattr(self, 'stop_dictating_action') and self.stop_dictating_action:
                self.stop_dictating_action.setVisible(self.is_dictating)
                self.stop_dictating_action.setEnabled(self.is_dictating)
        if sys.platform == 'darwin':
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(0, _apply)
        else:
            _apply()

    def _update_recording_menu_state(self):
        """Update the recording menu items based on current recording state (recorder host)."""
        def _apply():
            is_recording = self._is_recording_active()
            if hasattr(self, 'record_action_action') and self.record_action_action:
                self.record_action_action.setVisible(not is_recording)
                self.record_action_action.setEnabled(not is_recording)
            if hasattr(self, 'stop_recording_action') and self.stop_recording_action:
                self.stop_recording_action.setVisible(is_recording)
                self.stop_recording_action.setEnabled(is_recording)
        if sys.platform == 'darwin':
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(0, _apply)
        else:
            _apply()
    
    def _on_recording_started(self, action_id):
        """
        Handle recording started signal.
        
        When recording starts:
        - Update tray icon to tray-recording.png
        - Update menu state to show "Stop Recording" option
        """
        logger.info(f"Oracle: Recording started signal received for action {action_id}")
        self._update_recording_menu_state()
        # Update tray icon to show recording state
        self._update_tray_icon()
        # Update tray menu if it exists
        if hasattr(self, 'tray_icon') and self.tray_icon:
            try:
                # macOS: avoid recreating the tray icon during recording;
                # setContextMenu from a signal handler can trigger AppKit abort.
                if sys.platform != 'darwin':
                    self.create_tray_icon()
            except Exception as e:
                logger.debug(f"Could not update tray menu: {e}")
    
    def _on_recording_stopped(self, action_id):
        """
        Handle recording stopped signal.
        
        When recording stops:
        - Restore tray icon based on listening state (tray.png if listening, tray-disabled.png if not)
        - Update menu state to show "Start Recording" option
        - Reset the _recording_just_stopped flag after a delay (allows menu on next click)
        """
        logger.info(f"Oracle: Recording stopped signal received for action {action_id}")
        self._update_recording_menu_state()
        # Restore tray icon based on listening state
        self._update_tray_icon()
        # Update tray menu if it exists
        if hasattr(self, 'tray_icon') and self.tray_icon:
            try:
                # macOS: avoid recreating the tray icon during recording;
                # setContextMenu from a signal handler can trigger AppKit abort.
                if sys.platform != 'darwin':
                    self.create_tray_icon()
            except Exception as e:
                logger.debug(f"Could not update tray menu: {e}")
        
        # Reset the flag after a delay - this ensures the next click after stopping will show menu
        # The flag is set when user clicks to stop, and reset here after recording actually stops
        from PyQt6.QtCore import QTimer
        QTimer.singleShot(500, lambda: setattr(self, '_recording_just_stopped', False))
    
    def start_recording_action(self):
        """Start recording from context menu; headless recorder host handles it."""
        if not self._check_eula_accepted():
            return
        signal_manager.start_action_recording.emit()
    
    def stop_recording_action_handler(self):
        """Stop recording from context menu; headless recorder host handles it."""
        signal_manager.stop_action_recording.emit()
        self._update_recording_menu_state()
