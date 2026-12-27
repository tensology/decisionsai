"""
Action Playback Service

Handles action playback independently of the UI.
This service is always available and can trigger playback via signals.
"""

import logging
import json
import threading
from datetime import datetime
from distr.core.actions.compiler import compile_recording_file
from distr.core.db import get_session, Action
from distr.core.paths import RECORDINGS_DIR
from distr.core.safety.acting_lease import ActingLeaseError, desktop_acting_lease
from distr.core.safety.computer_gate import contains_hard_deny_text
from distr.core.signals import speak_text_directly_event_queue
from .player_process import ActionPlayerProcess
from pathlib import Path
from PySide6.QtCore import QObject, Signal, QTimer
from pynput import keyboard

logger = logging.getLogger(__name__)


class ActionPlaybackService(QObject):
    """Service for playing actions independently of UI"""
    
    playback_finished = Signal()  # Emitted when playback completes
    playback_failed = Signal(str)  # Emitted when playback fails (with error message)
    
    def __init__(self):
        super().__init__()
        self.current_playback_process = None
        self.current_action_id = None
        self.current_action_title = None
        self.escape_listener = None
        self.escape_lock = threading.Lock()
        self._pause_overlay = None
        self._is_paused = False
        self._lease_token = None

    def _release_lease(self):
        """Release desktop_acting_lease if currently held by playback."""
        token = self._lease_token
        self._lease_token = None
        if token:
            try:
                desktop_acting_lease.release(token)
            except Exception as exc:
                logger.debug("[ACTION PLAYBACK SERVICE] Lease release warning: %s", exc)

    def _preflight_safety_check(self, file_path: str, action_title: str) -> str | None:
        """Run SafetyGate Tier-1 hard-deny check on compiled typed steps before replay."""
        try:
            compiled = compile_recording_file(file_path, title=action_title)
            for step in compiled.steps:
                if step.kind == "type":
                    reason = contains_hard_deny_text(str(step.params.get("text") or ""))
                    if reason:
                        return f"Blocked by SafetyGate ({reason}) at step {step.index}"
        except Exception as exc:
            logger.debug("[ACTION PLAYBACK SERVICE] Pre-flight compile skipped: %s", exc)
        return None

    def get_playback_state(self) -> dict:
        """Return a JSON-serializable snapshot of playback state."""
        playing = bool(self.current_playback_process and self.current_playback_process.is_alive())
        return {
            "playing": playing,
            "paused": bool(self._is_paused) if playing else False,
            "action_id": self.current_action_id if playing else None,
            "action_title": self.current_action_title if playing else None,
        }

    def play_action_by_id(self, action_id: int):
        """Play a specific action by its database primary key."""
        try:
            logger.info(f"[ACTION PLAYBACK SERVICE] Received play action request for id={action_id}")
            with get_session() as session:
                action = session.query(Action).filter(Action.id == int(action_id)).first()
                if not action:
                    error_msg = f"Action {action_id} not found"
                    self.playback_failed.emit(error_msg)
                    speak_text_directly_event_queue(error_msg)
                    return
                self._play_resolved_action(session, action)
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error playing action id={action_id}: {e}", exc_info=True)
            error_msg = f"Error playing action: {str(e)}"
            self.playback_failed.emit(error_msg)
            speak_text_directly_event_queue(error_msg)

    def _play_resolved_action(self, session, action):
        """Validate a resolved Action row and launch playback."""
        if action.is_instruction:
            logger.warning(f"[ACTION PLAYBACK SERVICE] Action '{action.title}' is an instruction action, not a recorded action")
            error_msg = f"Action '{action.title}' is an instruction action, not a recorded action"
            self.playback_failed.emit(error_msg)
            speak_text_directly_event_queue(error_msg)
            return

        if not action.recording_filename:
            logger.warning(f"[ACTION PLAYBACK SERVICE] Action '{action.title}' has no recording file")
            error_msg = f"Action '{action.title}' has no recording file"
            self.playback_failed.emit(error_msg)
            speak_text_directly_event_queue(error_msg)
            return

        recording_path = (Path(RECORDINGS_DIR) / action.recording_filename).resolve()
        if not recording_path.exists():
            logger.error(f"[ACTION PLAYBACK SERVICE] Recording file not found: {recording_path}")
            error_msg = f"Recording file not found for action '{action.title}'"
            self.playback_failed.emit(error_msg)
            speak_text_directly_event_queue(error_msg)
            return

        action.last_run_date = datetime.utcnow()
        session.commit()

        logger.info(f"[ACTION PLAYBACK SERVICE] Starting playback for action '{action.title}' (ID: {action.id})")
        self.current_action_id = action.id
        self.current_action_title = action.title
        self._start_playback(str(recording_path), False, action.title)

    def play_recording_file(self, recording_filename: str):
        """Play a recording directly by filename (from RECORDINGS_DIR)."""
        try:
            recording_path = Path(RECORDINGS_DIR) / recording_filename
            recording_path = recording_path.resolve()
            if not recording_path.exists():
                error_msg = f"Recording file not found: {recording_filename}"
                logger.error(f"[ACTION PLAYBACK SERVICE] {error_msg}")
                self.playback_failed.emit(error_msg)
                return
            logger.info(f"[ACTION PLAYBACK SERVICE] Playing recording file: {recording_filename}")
            self._start_playback(str(recording_path), False, recording_filename)
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error playing recording file: {e}", exc_info=True)
            self.playback_failed.emit(f"Error playing recording: {str(e)}")

    def play_action_by_name(self, action_name: str):
        """Play an action by name or trigger word"""
        try:
            logger.info(f"[ACTION PLAYBACK SERVICE] Received play action request for: '{action_name}'")
            
            # Find action by name or trigger word
            with get_session() as session:
                action = None
                action_name_lower = action_name.lower().strip()
                
                # First, try exact title match
                action = session.query(Action).filter(Action.title.ilike(action_name)).first()
                if action:
                    logger.info(f"[ACTION PLAYBACK SERVICE] Found action by exact title match: '{action.title}'")
                
                # If no exact match, try partial title match
                if not action:
                    action = session.query(Action).filter(Action.title.ilike(f"%{action_name}%")).first()
                    if action:
                        logger.info(f"[ACTION PLAYBACK SERVICE] Found action by partial title match: '{action.title}'")
                
                # If still no match, search in trigger words
                if not action:
                    logger.info(f"[ACTION PLAYBACK SERVICE] Searching trigger words for '{action_name}'...")
                    all_actions = session.query(Action).all()
                    for a in all_actions:
                        # Check title (which is also a trigger word)
                        if a.title and action_name_lower == a.title.lower():
                            action = a
                            logger.info(f"[ACTION PLAYBACK SERVICE] Found action by title trigger: '{action.title}'")
                            break
                        
                        # Check additional trigger words
                        if a.additional_trigger_words:
                            try:
                                trigger_words = json.loads(a.additional_trigger_words)
                                if isinstance(trigger_words, list):
                                    for trigger in trigger_words:
                                        if trigger and action_name_lower == str(trigger).lower():
                                            action = a
                                            logger.info(f"[ACTION PLAYBACK SERVICE] Found action by trigger word '{trigger}': '{action.title}'")
                                            break
                                    if action:
                                        break
                            except (json.JSONDecodeError, TypeError) as e:
                                logger.warning(f"[ACTION PLAYBACK SERVICE] Error parsing trigger words for action {a.id}: {e}")
                                continue
                
                if not action:
                    logger.warning(f"[ACTION PLAYBACK SERVICE] Action '{action_name}' not found by title or trigger words")
                    error_msg = f"Action '{action_name}' not found"
                    self.playback_failed.emit(error_msg)
                    # Speak error via TTS
                    speak_text_directly_event_queue(error_msg)
                    return

                self._play_resolved_action(session, action)
                
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error playing action: {e}", exc_info=True)
            error_msg = f"Error playing action: {str(e)}"
            self.playback_failed.emit(error_msg)
            # Speak error via TTS
            speak_text_directly_event_queue(error_msg)
    
    def _start_playback(self, file_path: str, play_sticky: bool, action_title: str):
        """Start the playback process"""
        try:
            logger.info(f"[ACTION PLAYBACK SERVICE] Creating ActionPlayerProcess for file: {file_path}, play_sticky={play_sticky}")
            
            # Clean up any existing playback
            if self.current_playback_process:
                try:
                    self.current_playback_process.stop()
                except Exception:
                    pass
                self.current_playback_process = None
            self._release_lease()

            # Pre-flight SafetyGate Tier-1 check
            safety_block = self._preflight_safety_check(file_path, action_title)
            if safety_block:
                logger.warning("[ACTION PLAYBACK SERVICE] %s", safety_block)
                self.playback_failed.emit(safety_block)
                speak_text_directly_event_queue("Action blocked by safety gate.")
                return

            # Acquire exclusive desktop acting lease so playback never collides with Basejump Live
            try:
                holder = desktop_acting_lease.acquire(
                    "action-playback",
                    task_label=action_title,
                    ttl_s=300.0,
                )
                self._lease_token = holder.token
            except ActingLeaseError as lease_err:
                error_msg = str(lease_err)
                logger.warning("[ACTION PLAYBACK SERVICE] Lease busy: %s", error_msg)
                self.playback_failed.emit(error_msg)
                speak_text_directly_event_queue("Desktop control is currently busy. Try again in a moment.")
                return

            # Create and start playback process
            self.current_playback_process = ActionPlayerProcess(
                file_path=file_path,
                play_sticky=play_sticky
            )
            
            logger.info(f"[ACTION PLAYBACK SERVICE] Starting playback process...")
            success, error = self.current_playback_process.start()
            
            if not success:
                logger.error(f"[ACTION PLAYBACK SERVICE] Failed to start playback process: {error}")
                self._release_lease()
                error_msg = error or "Failed to start playback"
                self.playback_failed.emit(error_msg)
                # Speak error via TTS
                speak_text_directly_event_queue(error_msg)
                self.current_playback_process = None
                return
            
            logger.info(f"[ACTION PLAYBACK SERVICE] Playback process started successfully, monitoring status...")
            
            # Speak "Running action X" AFTER playback has started
            speak_text_directly_event_queue(f"Running action {action_title}")
            logger.info(f"[ACTION PLAYBACK SERVICE] Spoke 'Running action {action_title}' via TTS after playback started")
            
            # Start Escape key listener to stop playback
            self._start_escape_listener()
            
            # Monitor playback completion in background
            def check_playback_status():
                if not self.current_playback_process:
                    return
                
                if not self.current_playback_process.is_alive():
                    # Process finished, check result
                    success, error = self.current_playback_process.wait_for_completion(timeout=0.1)
                    if success:
                        logger.info(f"[ACTION PLAYBACK SERVICE] Playback completed successfully")
                        self._on_playback_finished()
                    else:
                        logger.error(f"[ACTION PLAYBACK SERVICE] Playback failed: {error}")
                        self._on_playback_failed(error or "Playback failed")
                    # Clean up
                    self.current_playback_process = None
                else:
                    # Still playing, check again in 500ms
                    QTimer.singleShot(500, check_playback_status)
            
            # Start monitoring
            QTimer.singleShot(500, check_playback_status)
            
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error starting playback: {e}", exc_info=True)
            self.playback_failed.emit(f"Error starting playback: {str(e)}")
    
    def _on_playback_finished(self):
        """Handle successful playback completion"""
        # Stop escape listener and release desktop acting lease
        self._stop_escape_listener()
        self._release_lease()
        
        # Clean up playback process
        if self.current_playback_process:
            try:
                self.current_playback_process.stop()
            except Exception:
                pass
            self.current_playback_process = None

        # Emit signal for UI updates (if window exists) and TTS
        self.playback_finished.emit()
        
        # Emit global signal for workflow listeners and other subscribers
        from distr.core.signals import signal_manager
        signal_manager.action_playback_finished.emit()
        signal_manager.emit_hide_player_window()
        
        # Speak "Done" via TTS
        speak_text_directly_event_queue("Done")
        logger.info("[ACTION PLAYBACK SERVICE] Playback completed - spoke 'Done' via TTS")
    
    def _on_playback_failed(self, error_message: str):
        """Handle failed playback"""
        # Stop escape listener and release desktop acting lease
        self._stop_escape_listener()
        self._release_lease()
        
        # Clean up playback process
        if self.current_playback_process:
            try:
                self.current_playback_process.stop()
            except Exception:
                pass
            self.current_playback_process = None

        # Emit signal for UI updates (if window exists)
        self.playback_failed.emit(error_message)
        
        # Emit global signal for workflow listeners and other subscribers
        from distr.core.signals import signal_manager as _sm
        _sm.action_playback_stopped.emit(error_message)
        
        # Speak error via TTS
        error_text = f"Action playback failed: {error_message}"
        if len(error_text) > 100:
            error_text = "Action playback failed"
        speak_text_directly_event_queue(error_text)
        logger.warning(f"[ACTION PLAYBACK SERVICE] Playback failed: {error_message} - spoke error via TTS")
    
    def _start_escape_listener(self):
        """Start listening for Escape (stop) and Ctrl+Space (pause/resume) during playback.
        
        Uses macOS NSEvent global monitor on darwin, pynput on other platforms.
        """
        try:
            import sys
            if sys.platform == 'darwin':
                self._start_macos_escape_listener()
                return
            
            # Use pynput on other platforms
            self._ctrl_held = False

            def on_press(key):
                try:
                    if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
                        self._ctrl_held = True
                    elif key == keyboard.Key.esc:
                        logger.info("[ACTION PLAYBACK SERVICE] Escape pressed - stopping playback")
                        self._stop_playback()
                        return False  # Stop listener
                    elif key == keyboard.Key.space and self._ctrl_held:
                        logger.info("[ACTION PLAYBACK SERVICE] Ctrl+Space pressed - toggling pause")
                        QTimer.singleShot(0, self._toggle_pause_playback)
                except Exception as e:
                    logger.error(f"[ACTION PLAYBACK SERVICE] Error in key listener: {e}")
            
            def on_release(key):
                if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
                    self._ctrl_held = False
            
            self.escape_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
            self.escape_listener.start()
            logger.info("[ACTION PLAYBACK SERVICE] Started Escape/Ctrl+Space key listener for playback")
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error starting key listener: {e}", exc_info=True)
    
    def _start_macos_escape_listener(self):
        """Start macOS key listener — global + local so Escape works when DecisionsAI is focused."""
        try:
            from distr.core.actions.key_monitor import MacEscapeMonitor

            self.escape_listener = MacEscapeMonitor(
                on_escape=lambda: QTimer.singleShot(0, self._stop_playback),
                on_ctrl_space=lambda: QTimer.singleShot(0, self._toggle_pause_playback),
            )
            if self.escape_listener.start():
                logger.info("[ACTION PLAYBACK SERVICE] Started macOS Escape/Ctrl+Space key listener")
            else:
                self.escape_listener = None
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error starting macOS key listener: {e}", exc_info=True)
            self.escape_listener = None
    
    def _stop_escape_listener(self):
        """Stop the Escape/Space key listener"""
        try:
            if self.escape_listener:
                import sys
                if sys.platform == 'darwin':
                    try:
                        self.escape_listener.stop()
                        logger.info("[ACTION PLAYBACK SERVICE] Stopped macOS key listener")
                    except Exception as e:
                        logger.warning(f"[ACTION PLAYBACK SERVICE] Error removing macOS monitor: {e}")
                else:
                    self.escape_listener.stop()
                    logger.info("[ACTION PLAYBACK SERVICE] Stopped key listener")
                self.escape_listener = None
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error stopping key listener: {e}", exc_info=True)
        # Clean up pause overlay
        if self._pause_overlay:
            try:
                self._pause_overlay.cleanup()
            except Exception:
                pass
            self._pause_overlay = None
        self._is_paused = False

    def _toggle_pause_playback(self):
        """Toggle pause/resume on the current playback."""
        if not self.current_playback_process or not self.current_playback_process.is_alive():
            return
        if self._is_paused:
            # Resume
            self._is_paused = False
            self.current_playback_process.resume()
            logger.info("[ACTION PLAYBACK SERVICE] Playback resumed")
            speak_text_directly_event_queue("Resumed")
            if self._pause_overlay:
                self._pause_overlay.dismiss()
        else:
            # Pause
            self._is_paused = True
            self.current_playback_process.pause()
            logger.info("[ACTION PLAYBACK SERVICE] Playback paused")
            speak_text_directly_event_queue("Paused")
            try:
                from distr.gui.countdown_overlay import PauseOverlay
                if not self._pause_overlay:
                    self._pause_overlay = PauseOverlay()
                self._pause_overlay.show_on_cursor_screen()
            except Exception as e:
                logger.error(f"[ACTION PLAYBACK SERVICE] Error showing pause overlay: {e}")
    
    def _stop_playback(self):
        """Stop the current playback"""
        try:
            logger.info("[ACTION PLAYBACK SERVICE] Stopping playback")
            
            # Stop the playback process
            if self.current_playback_process:
                self.current_playback_process.stop()
            
            # Stop escape listener and release desktop acting lease
            self._stop_escape_listener()
            self._release_lease()
            
            # Clean up
            self.current_playback_process = None
            
            # Emit signal for UI updates
            self.playback_failed.emit("Playback stopped by user")
            
            # Emit global signal for workflow listeners and other subscribers
            from distr.core.signals import signal_manager as _sm
            _sm.action_playback_stopped.emit("Playback stopped by user")
            _sm.emit_hide_player_window()
            
            # Speak via TTS
            speak_text_directly_event_queue("Action Stopped")
            logger.info("[ACTION PLAYBACK SERVICE] Playback stopped - spoke 'Action Stopped' via TTS")
        except Exception as e:
            logger.error(f"[ACTION PLAYBACK SERVICE] Error stopping playback: {e}", exc_info=True)
    
    def stop_action(self):
        """Public method to stop the current action playback"""
        self._stop_playback()
    
    def stop(self):
        """Stop the service (alias for stop_action for shutdown compatibility)"""
        self._stop_playback()

