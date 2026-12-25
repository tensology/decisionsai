"""Oracle hold-to-talk, voice state, and interaction visual reconciliation."""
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
from distr.gui.oracle.chat_bubble import ChatBubbleWidget
from distr.gui.oracle.event_dispatcher import EventHookDispatcher
from distr.gui.oracle.file_drop import FileDropMixin
from distr.gui.oracle.global_ptt_hotkey import GlobalPttHotkeyListener
from distr.gui.oracle.glow_engine import GlowEngine
from distr.gui.oracle.hidden_voice_indicator import HiddenVoiceIndicator
from distr.gui.oracle.menu import MenuTrayMixin, get_available_skins_for_menu
from distr.gui.oracle.lifecycle import LifecycleMixin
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


class OracleVoiceStateMixin:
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

        if bool(getattr(self, "_live_desktop_active", False)):
            if self.dragging:
                return
            self.hold_to_talk_active = True
            self._live_ptt_active = True
            self._event_dispatcher.fire_hook("ptt_active", trigger="oracle:live_ptt_mouse_down")
            live_bridge = getattr(self, "_live_desktop_runtime", None)
            if live_bridge is not None and hasattr(live_bridge, "begin_ptt_turn"):
                live_bridge.begin_ptt_turn()
            return
        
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
        try:
            from distr.core.turn_runtime.prewarm import trigger_ptt_prewarm_async

            trigger_ptt_prewarm_async()
        except Exception:
            pass
    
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
        
        was_live_ptt = bool(getattr(self, "_live_ptt_active", False))
        self._live_ptt_active = False

        # Emit stop signal if PTT was actually requested on the main voice pipeline
        if self.ptt_requested:
            self.ptt_requested = False
            logging.info("[ORACLE] stop_hold_to_talk: emitting push_to_talk_stop")
            signal_manager.push_to_talk_stop.emit()

        live_bridge = getattr(self, "_live_desktop_runtime", None)
        if live_bridge is not None and hasattr(live_bridge, "end_ptt_turn"):
            live_bridge.end_ptt_turn()
        
        # Always clean up PTT state and revert hook
        self._cleanup_ptt()
        self._reconcile_interaction_visual_state("ptt_release")
        if not was_live_ptt and not bool(getattr(self, "_live_desktop_active", False)):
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

