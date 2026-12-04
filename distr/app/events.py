"""Agent event-queue dispatcher mixin for the Application class.

Handles all events coming from the agent subprocess via ``agent_event_queue``.
The giant ``check_agent_events`` method is split into per-domain helpers so each
handler stays readable.
"""

import logging
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import QTimer
from PyQt6 import QtWidgets

from distr.core.signals import signal_manager
from distr.core.runtime_lifecycle import append_runtime_event
from distr.core.dock_app import check_dock_activation_request
from distr.core.settings import load_settings_from_db, save_settings_to_db
from distr.core.integrations.telegram.response_format import (
    determine_response_format,
    load_response_format_settings,
)
from distr.core.human_engagement import (
    EngagementAttachment,
    EngagementIntent,
    HumanEngagementService,
    is_low_value_status_text,
    record_remote_reply_context,
)

logger = logging.getLogger(__name__)


class EventHandlerMixin:
    """Dispatches agent-process events to the appropriate handler."""

    # ------------------------------------------------------------------
    # Public entry point (called by QTimer in Application.__init__)
    # ------------------------------------------------------------------

    def check_agent_events(self):
        """Check for events from the agent process.

        Uses a bounded drain loop with ``get_nowait()`` directly (no
        ``empty()`` pre-check) to avoid the TOCTOU race where another
        thread drains the queue between the ``empty()`` call and the
        ``get_nowait()`` call.  The loop is capped at 50 events per
        tick to prevent starvation of the Qt event loop.
        """
        check_dock_activation_request(self)
        import queue as _queue

        # Lazy-init event dedup cache
        if not hasattr(self, '_event_dedup_cache'):
            self._event_dedup_cache = {}
        else:
            # Periodic cleanup: remove entries older than 10s to prevent unbounded growth
            now = time.time()
            self._event_dedup_cache = {
                k: v for k, v in self._event_dedup_cache.items() if now - v < 10.0
            }

        drain_started = time.perf_counter()
        processed = 0
        try:
            queue_depth_before = self.agent_event_queue.qsize()
        except (AttributeError, NotImplementedError):
            queue_depth_before = None

        # Prefer a short wall-clock budget over a low fixed count: token bursts
        # are cheap, while a slow handler must yield back to Qt quickly.
        for _ in range(200):
            if processed and time.perf_counter() - drain_started >= 0.008:
                break
            try:
                raw_event = self.agent_event_queue.get_nowait()
                if isinstance(raw_event, dict):
                    event = raw_event.get("type") or raw_event.get("event")
                    data = dict(raw_event)
                    data.pop("type", None)
                    data.pop("event", None)
                elif isinstance(raw_event, (tuple, list)) and len(raw_event) >= 2:
                    event, data = raw_event[0], raw_event[1]
                else:
                    logger.warning("[EVENT QUEUE] Ignoring malformed event: %r", raw_event)
                    continue
                if event == "chat_stream_token":
                    logger.debug("[EVENT QUEUE] Received stream token (%d chars)", len(data.get("token", "")))
                elif event == "tts_level":
                    logger.debug("[EVENT QUEUE] Received %d tts levels", len(data.get("levels") or []))
                else:
                    logger.info("[EVENT QUEUE] Received event: %s with data: %s", event, data)
                event_started = time.perf_counter()
                self._dispatch_agent_event(event, data)
                processed += 1
                event_elapsed = time.perf_counter() - event_started
                if event_elapsed >= 0.100:
                    logger.warning(
                        "[UI WATCHDOG] Slow agent event handler: event=%s elapsed=%.3fs",
                        event,
                        event_elapsed,
                    )
            except _queue.Empty:
                break
            except Exception as e:
                logger.error(f"Error processing agent event: {e}")

        drain_elapsed = time.perf_counter() - drain_started
        if drain_elapsed >= 0.100 or (queue_depth_before is not None and queue_depth_before > 200):
            try:
                queue_depth_after = self.agent_event_queue.qsize()
            except (AttributeError, NotImplementedError):
                queue_depth_after = None
            logger.warning(
                "[UI WATCHDOG] Agent event drain pressure: processed=%d elapsed=%.3fs "
                "queue_before=%s queue_after=%s",
                processed,
                drain_elapsed,
                queue_depth_before,
                queue_depth_after,
            )

    # ------------------------------------------------------------------
    # Dispatcher
    # ------------------------------------------------------------------

    def _dispatch_agent_event(self, event: str, data: dict):
        """Route *event* to the correct handler method."""

        from distr.core.speech_turn_gate import gate_for
        gate = gate_for(self)
        if event == "chat_stream_started":
            gate.signal("stream:" + str(data.get("chat_id")), True)
            self._speech_gate_stream_id = data.get("chat_id")
        elif event == "chat_stream_token":
            gate.signal("stream_token")
        elif event in {"chat_stream_finished", "chat_stream_error"}:
            gate.signal("stream:" + str(data.get("chat_id") or getattr(self, "_speech_gate_stream_id", None)), False)
        elif event in {"stt_capture_started", "dictation_started", "dictation_processing_started", "tts_started"}:
            gate.signal("playback" if event == "tts_started" else "capture", True)
        elif event in {"stt_capture_stopped", "dictation_stopped", "dictation_processing_finished", "playback_finished", "tts_stopped", "tts_error"}:
            gate.signal("playback" if event in {"playback_finished", "tts_stopped", "tts_error"} else "capture", False)
        elif event == "remote_turn_signal":
            gate.signal("remote:" + str(data.get("kind")), bool(data.get("active")))
            return
        if event == "background_speech_ready":
            from distr.core.speech_turn_gate import deliver_focused, submit_background
            if gate.active or gate.busy() or gate.last_signal > data.get("_turn_gate_signal_at", float("-inf")):
                submit_background(self, data)
            else:
                deliver_focused(self, data)
            return

        # --- Telegram transcription ---
        if event == 'telegram_transcription_result':
            self._evt_telegram_transcription(data)

        # --- STT / dictation / hands-free ---
        elif event in ('stt_ready', 'stt_capture_started', 'stt_capture_stopped',
                        'stt_hands_free_glow_on', 'stt_hands_free_glow_off',
                        'dictation_started', 'dictation_stopped', 'dictation_processing_started',
                        'dictation_processing_finished', 'set_dictating',
                        'hands_free_mode_changed'):
            self._evt_stt_dictation(event, data)

        # --- TTS / player ---
        elif event == 'tts_level':
            self._evt_tts_level(data)
        elif event in ('tts_started', 'playback_finished', 'tts_stopped', 'tts_error'):
            self._evt_tts_player(event, data)

        # --- Listening state ---
        elif event == 'voice_set_is_listening':
            self._evt_voice_listening(data)

        # --- Oracle ---
        elif event in ('oracle_change', 'change_oracle', 'hide_oracle', 'show_oracle'):
            self._evt_oracle(event, data)

        # --- Chat lifecycle ---
        elif event in ('chat_created', 'chat_updated', 'chat_deleted',
                        'current_chat_changed', 'model_hot_reload', 'load_chat'):
            self._evt_chat_lifecycle(event, data)

        # --- Agent-to-agent progress (the other agent replying while we wait) ---
        elif event == 'agent_reply_progress':
            signal_manager.agent_reply_progress.emit(dict(data) if isinstance(data, dict) else {})
        elif event == 'remote_chat_turn_progress':
            from distr.core.initiative.job_progress import on_remote_chat_turn_event

            on_remote_chat_turn_event(data)

        # --- Chat stream ---
        elif event in ('chat_stream_started', 'chat_stream_token',
                        'chat_stream_finished', 'chat_stream_error',
                        'typing_indicator_changed', 'chat_message_added',
                        'transcription_progress', 'tool_executed'):
            self._evt_chat_stream(event, data)

        # --- Actions ---
        elif event in ('action_created', 'start_action_recording',
                        'stop_action_recording', 'play_action_by_name',
                        'stop_action', 'send_text_input', 'speak_text_directly',
                        'speak_on_desktop',
                        'transcription_for_action_name', 'set_action_name'):
            self._evt_actions(event, data)

        # --- Board and workflow updates ---
        elif event == 'kanban_ticket_moved':
            from distr.core.kanban.realtime import publish_ticket_move

            publish_ticket_move(**data)

        elif event == 'step_runner_updated':
            try:
                from distr.gui.web.workflow_events import increment_workflow_updated
                increment_workflow_updated()
            except ImportError:
                pass

        # --- Workflow feedback ---
        elif event == 'step_waiting_for_feedback':
            self._evt_step_waiting_for_feedback(data)

        # --- Telegram send ---
        elif event == 'send_to_telegram':
            self._evt_send_to_telegram(data)
        elif event == 'telegram_run_record':
            from distr.core.telegram_run_record import run_record_for
            manager = getattr(self, "telegram_manager", None)
            if manager is not None:
                run_record_for(manager).update(data["key"], data["text"])
            else:
                logger.warning("Telegram run record manager unavailable")
        elif event == 'input_delivery_result':
            manager = getattr(self, "telegram_manager", None)
            if data.get("external_surface") == "remote" and manager:
                manager._send_websocket_message({
                    "type": "remote_agent_response", "request_id": data.get("external_request_id"),
                    "data": {"text": data["text"], "error": data.get("error"), "audio": None,
                             "audio_pending": False, "audio_streamed": False},
                })
            elif data.get("is_telegram") and manager:
                manager.send_to_telegram(text=data["text"])
            elif data.get("error"):
                signal_manager.chat_stream_error.emit(data["text"])
        elif event == 'send_to_remote':
            self._evt_send_to_remote(data)
        elif event == 'send_file_to_telegram':
            self._evt_send_file_to_telegram(data)

        # --- Misc ---
        elif event == 'exit_app':
            logger.info("[EVENT QUEUE] Received exit_app event from agent process - quitting application")
            append_runtime_event("event_queue_exit_app", source="agent_process")
            self.quit()
        elif event == 'restart_app':
            logger.info("[EVENT QUEUE] Received restart_app event from agent process - restarting application")
            append_runtime_event("event_queue_restart_app", source="agent_process")
            if hasattr(self, 'oracle_window') and self.oracle_window:
                self.oracle_window.restart_app()
            else:
                logger.warning("[EVENT QUEUE] No oracle_window available for restart")
        elif event == 'agent_ready':
            self._agent_lifecycle_state = 'ready'
            self._agent_ready_since_restart = True
            self._agent_ready_at = time.monotonic()
            self._last_agent_health_ack = self._agent_ready_at
            self._agent_health_probe_sent_at = None
            logger.info("[HEALTH CHECK] Agent reported ready (pid=%s)", (data or {}).get('pid') if isinstance(data, dict) else None)
        elif event == 'agent_health_ack':
            self._last_agent_health_ack = time.monotonic()
            self._agent_health_probe_sent_at = None
            logger.debug("[HEALTH CHECK] Agent command heartbeat acknowledged")
        elif event == 'get_current_mouse_screen':
            self._evt_get_mouse_screen()
        elif event == 'file_operation_confirmation_request':
            self._evt_file_operation_confirmation(data)
        elif event == 'confirmation_request':
            self._evt_generic_confirmation(data)
        elif event == 'rename_preview_request':
            self._evt_rename_preview(data)

    def _force_oracle_idle_if_ptt_stale(self, reason: str) -> None:
        """Recover Oracle hook when ptt_active is stale.

        If hook is still `ptt_active` but the Oracle window no longer has an
        active hold-to-talk request, force the hook back to idle.
        """
        try:
            if not hasattr(self, 'oracle_window') or not self.oracle_window:
                return
            ow = self.oracle_window
            dispatcher = getattr(ow, '_event_dispatcher', None)
            if not dispatcher:
                return
            if dispatcher.get_current_hook() != "ptt_active":
                return

            hold_active = bool(getattr(ow, 'hold_to_talk_active', False))
            ptt_requested = bool(getattr(ow, 'ptt_requested', False))
            if hold_active or ptt_requested:
                return

            logger.warning("[EVENT QUEUE] Oracle hook stale on ptt_active; forcing idle (%s)", reason)
            dispatcher.force_idle(reason=reason)
        except Exception:
            logger.debug("[EVENT QUEUE] Failed stale-ptt idle recovery", exc_info=True)

    # ------------------------------------------------------------------
    # STT / dictation
    # ------------------------------------------------------------------

    def _evt_stt_dictation(self, event, data):
        if event == 'stt_ready':
            logger.info("[EVENT QUEUE] STT ready - PTT is now safe to use")
            signal_manager.stt_ready.emit()
        elif event == 'stt_capture_started':
            signal_manager.stt_capture_started.emit()
        elif event == 'stt_capture_stopped':
            signal_manager.stt_capture_stopped.emit()
        elif event == 'stt_hands_free_glow_on':
            signal_manager.stt_hands_free_glow_on.emit()
        elif event == 'stt_hands_free_glow_off':
            signal_manager.stt_hands_free_glow_off.emit()
        elif event == 'dictation_started':
            signal_manager.dictation_started.emit()
        elif event == 'dictation_stopped':
            signal_manager.dictation_stopped.emit()
        elif event == 'dictation_processing_started':
            signal_manager.dictation_processing_started.emit()
        elif event == 'dictation_processing_finished':
            signal_manager.dictation_processing_finished.emit()
        elif event == 'set_dictating':
            enabled = bool(data.get('enabled', False))
            self._send_command_to_agent('set_dictating', {'enabled': enabled})
        elif event == 'hands_free_mode_changed':
            enabled = bool(data.get('enabled', False))
            if data.get('dictation'):
                self._send_command_to_agent('set_hands_free', {'enabled': enabled, 'dictation': True})
            elif getattr(self, 'oracle_window', None):
                if enabled:
                    self.oracle_window.enable_hands_free()
                else:
                    self.oracle_window.disable_hands_free(clear_pending_restore=True)

    # ------------------------------------------------------------------
    # TTS / player
    # ------------------------------------------------------------------

    def _evt_tts_player(self, event, data):
        # Lazy-init TTS UI lifecycle state
        if not hasattr(self, '_tts_active_sessions'):
            self._tts_active_sessions = 0
        if not hasattr(self, '_tts_pending_non_interrupt_closes'):
            self._tts_pending_non_interrupt_closes = 0
        if not hasattr(self, '_tts_non_interrupt_fallback_timer'):
            self._tts_non_interrupt_fallback_timer = QTimer(self)
            self._tts_non_interrupt_fallback_timer.setSingleShot(True)
            self._tts_non_interrupt_fallback_timer.timeout.connect(self._on_tts_non_interrupt_fallback_timeout)
        if not hasattr(self, '_tts_player_generation'):
            self._tts_player_generation = 0
        if not hasattr(self, '_tts_current_playback_id'):
            self._tts_current_playback_id = None
        if not hasattr(self, '_tts_current_playback_source'):
            self._tts_current_playback_source = None
        if not hasattr(self, '_tts_interrupt_barrier_until'):
            self._tts_interrupt_barrier_until = 0.0
        if event == 'tts_started':
            source = data.get("source") if isinstance(data, dict) else None
            if source not in ("transport", "direct_desktop"):
                logger.info(
                    "[EVENT QUEUE] Ignoring unsupported tts_started source=%s",
                    source or "provider",
                )
                return

            playback_id = data.get("playback_id")
            if not playback_id:
                playback_id = f"provider-{uuid.uuid4()}"
                logger.info(
                    "[EVENT QUEUE] Using provisional playback id for %s tts_started",
                    source,
                )
            if (
                time.time() < self._tts_interrupt_barrier_until
                and self._tts_active_sessions <= 0
            ):
                logger.warning(
                    "[EVENT QUEUE] Ignoring stale tts_started during interrupt barrier playback_id=%s",
                    playback_id,
                )
                return
            if playback_id == self._tts_current_playback_id:
                logger.debug("[EVENT QUEUE] Duplicate tts_started playback_id=%s", playback_id)
                return

            if (
                source == "transport"
                and getattr(self, '_tts_current_playback_source', None) == "direct_desktop"
            ):
                self._tts_current_playback_id = playback_id
                self._tts_current_playback_source = source
                logger.info(
                    "[EVENT QUEUE] Promoted provisional TTS playback to transport id=%s",
                    playback_id,
                )
                return

            # Dedup bursty duplicate starts (e.g., direct speak + provider start).
            # Some paths emit two near-identical tts_started events within ~1s,
            # which creates double session accounting and choppy/non-fluid playback.
            dedup_key = ('tts_started',)
            now = time.time()
            last_time = self._event_dedup_cache.get(dedup_key, 0)
            player_visible = bool(
                hasattr(self, 'player_window') and self.player_window and self.player_window.isVisible()
            )
            if now - last_time < 1.2 and self._tts_active_sessions > 0:
                logger.debug(
                    "[EVENT QUEUE] Dedup: skipping duplicate tts_started (dt=%.3fs active_sessions=%d visible=%s)",
                    now - last_time,
                    self._tts_active_sessions,
                    player_visible,
                )
                return
            self._event_dedup_cache[dedup_key] = now
            self._tts_current_playback_id = playback_id
            self._tts_current_playback_source = source
            self._tts_active_sessions = 1
            self.last_tts_start_time = time.time()
            logger.info(
                "[EVENT QUEUE] tts_started: active_sessions=%d player_visible=%s",
                self._tts_active_sessions,
                player_visible,
            )
            self._set_oracle_talking(True, "tts_started")
            if not hasattr(self, '_player_safety_timer'):
                self._player_safety_timer = QTimer(self)
                self._player_safety_timer.setSingleShot(True)
                self._player_safety_timer.timeout.connect(self._on_player_safety_timeout)
            self._player_safety_timer.start(300000)
            self._tts_player_generation += 1
            player_generation = self._tts_player_generation
            if hasattr(self, 'oracle_window') and self.oracle_window:
                if hasattr(self.oracle_window, 'position_player_window'):
                    self.oracle_window.position_player_window()
            QTimer.singleShot(20, lambda gen=player_generation: self._emit_player_signal_if_tts_active(gen, "show"))
            QTimer.singleShot(20, lambda gen=player_generation: self._emit_player_signal_if_tts_active(gen, "play"))

        elif event == 'playback_finished':
            playback_id = data.get("playback_id") if isinstance(data, dict) else None
            if playback_id and playback_id != self._tts_current_playback_id:
                logger.warning(
                    "[EVENT QUEUE] Ignoring stale playback_finished id=%s current=%s",
                    playback_id,
                    self._tts_current_playback_id,
                )
                return
            logger.info("[EVENT QUEUE] Playback finished event received - closing player immediately")
            # playback_finished is authoritative end-of-utterance for normal paths
            self._tts_active_sessions = max(0, self._tts_active_sessions - 1)
            if self._tts_pending_non_interrupt_closes > 0:
                self._tts_pending_non_interrupt_closes = max(0, self._tts_pending_non_interrupt_closes - 1)
            logger.info(
                "[EVENT QUEUE] playback_finished: active_sessions=%d pending_non_interrupt=%d",
                self._tts_active_sessions,
                self._tts_pending_non_interrupt_closes,
            )
            if hasattr(self, '_player_safety_timer') and self._player_safety_timer.isActive():
                self._player_safety_timer.stop()
            if self._tts_active_sessions <= 0:
                self._tts_current_playback_id = None
                self._tts_current_playback_source = None
                self._tts_player_generation += 1
            # Important: do NOT cancel fallback if there are still pending non-interrupt
            # closes (multi-utterance/subagent bursts may emit fewer playback_finished events).
            if self._tts_pending_non_interrupt_closes <= 0:
                if hasattr(self, '_tts_non_interrupt_fallback_timer') and self._tts_non_interrupt_fallback_timer.isActive():
                    self._tts_non_interrupt_fallback_timer.stop()
            else:
                if hasattr(self, '_tts_non_interrupt_fallback_timer'):
                    self._tts_non_interrupt_fallback_timer.start(2500)
            self._close_player_if_tts_complete("playback_finished")

        elif event == 'read_aloud_finished':
            # A deliberate read-aloud (About "Read about") finished. It never goes
            # through the player window, so the caller's button needs this to reset.
            logger.info("[EVENT QUEUE] Read-aloud finished")
            signal_manager.read_aloud_finished.emit()

        elif event == 'tts_stopped':
            duration = data.get('duration', 0.0)
            logger.info(f"[EVENT QUEUE] TTS stopped event received, duration: {duration}")
            interrupted = bool(data.get('interrupted', False))
            logger.info(
                "[EVENT QUEUE] tts_stopped details: interrupted=%s active_sessions=%d",
                interrupted,
                self._tts_active_sessions,
            )
            # Dedup all bursty tts_stopped events (interrupt and non-interrupt).
            # We round duration to reduce float jitter while still distinguishing
            # genuinely different utterances.
            # An explicit interrupt and the provider/transport cleanup it
            # triggers can report the same zero-duration stop with different
            # ``interrupted`` flags. Treat that burst as one terminal event.
            # Otherwise the player generation advances more than once and a
            # late callback can reopen or flicker the player.
            normalized_duration = round(float(duration or 0.0), 1)
            dedup_key = (
                ('tts_stopped', 'zero')
                if normalized_duration <= 0.0
                else ('tts_stopped', interrupted, normalized_duration)
            )
            now = time.time()

            # A provider's zero-duration completion is not authoritative
            # while transport playback is active. Do not put it in the
            # deduplication cache: a real interruption may arrive immediately
            # afterwards and must still close the player.
            if duration <= 0.0 and not interrupted and self._tts_active_sessions > 0:
                logger.warning(
                    "[EVENT QUEUE] Ignoring zero-duration tts_stopped while playback is active "
                    "(active_sessions=%d). Waiting for playback_finished or safety fallback.",
                    self._tts_active_sessions,
                )
                return

            last_time = self._event_dedup_cache.get(dedup_key, 0)
            if now - last_time < 0.6:
                logger.debug(
                    "[EVENT QUEUE] Dedup: skipping duplicate tts_stopped interrupted=%s duration=%.3f",
                    interrupted,
                    float(duration or 0.0),
                )
                return
            self._event_dedup_cache[dedup_key] = now

            # Interrupt stops are authoritative. Zero-duration non-interrupt
            # stops only close the player when no active playback session exists;
            # otherwise they can race ahead of audio and make TTS look silent.
            if interrupted or duration <= 0.0:
                logger.info("[EVENT QUEUE] TTS interrupted (duration <= 0), closing player immediately")
                self._tts_interrupt_barrier_until = time.time() + 0.5
                self._tts_active_sessions = 0
                self._tts_pending_non_interrupt_closes = 0
                self._tts_current_playback_id = None
                self._tts_current_playback_source = None
                self._tts_player_generation += 1
                if hasattr(self, '_player_safety_timer') and self._player_safety_timer.isActive():
                    self._player_safety_timer.stop()
                if hasattr(self, '_tts_non_interrupt_fallback_timer') and self._tts_non_interrupt_fallback_timer.isActive():
                    self._tts_non_interrupt_fallback_timer.stop()
                self._close_player_if_tts_complete("tts_stopped interrupt")
            else:
                # Provider synthesis completion is not playback completion.
                # The correlated transport playback_finished event is the sole
                # normal authority, avoiding cross-producer queue reordering.
                if (
                    not data.get("playback_id")
                    and getattr(self, '_tts_current_playback_source', None) != "direct_desktop"
                ):
                    logger.debug(
                        "[EVENT QUEUE] Ignoring uncorrelated provider tts_stopped duration=%.3f",
                        float(duration or 0.0),
                    )
                    return
                # Normal non-interrupt stop: playback may still be draining.
                if self._tts_active_sessions <= 0:
                    logger.warning(
                        "[EVENT QUEUE] Non-interrupt tts_stopped with no confirmed transport playback "
                        "(duration=%.3f). Player was not opened; ignoring close.",
                        float(duration or 0.0),
                    )
                    return
                # Track this utterance as awaiting playback_finished, but keep a
                # duration-aware fallback for transports that never emit it.
                self._tts_pending_non_interrupt_closes += 1
                fallback_ms = int(max(3000, min(90000, (float(duration) * 1000.0) + 1500.0)))
                if hasattr(self, '_tts_non_interrupt_fallback_timer'):
                    self._tts_non_interrupt_fallback_timer.start(fallback_ms)
                logger.info(
                    "[EVENT QUEUE] Non-interrupt tts_stopped received; waiting for playback_finished (fallback=%dms active_sessions=%d pending=%d)",
                    fallback_ms,
                    self._tts_active_sessions,
                    self._tts_pending_non_interrupt_closes,
                )

        elif event == 'tts_error':
            self._set_oracle_talking(False, "tts_error")
            provider = data.get('provider', 'TTS')
            error_type = data.get('error_type', 'unknown')
            message = data.get('message', 'An error occurred with the TTS service')
            now = time.time()
            last_key = getattr(self, '_last_tts_error_key', None)
            last_at = getattr(self, '_last_tts_error_at', 0.0)
            error_key = (provider, error_type, message)
            is_duplicate = error_key == last_key and now - last_at < 60.0
            self._last_tts_error_key = error_key
            self._last_tts_error_at = now
            if is_duplicate:
                logger.debug(f"[EVENT QUEUE] Suppressed duplicate {provider} TTS error ({error_type})")
                return
            logger.warning(f"[EVENT QUEUE] {provider} TTS unavailable ({error_type}): {message}")
            msg_box = QtWidgets.QMessageBox()
            msg_box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
            msg_box.setWindowTitle(f"{provider} TTS Error")
            msg_box.setText(message)
            msg_box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
            msg_box.setStyleSheet("""
                QMessageBox { background-color: #343541; color: #ececf1; }
                QMessageBox QLabel { color: #ececf1; font-size: 14px; }
                QMessageBox QPushButton {
                    background-color: #007bff; color: white; border: none;
                    padding: 10px 20px; border-radius: 4px; font-weight: bold;
                    font-size: 14px; min-width: 100px;
                }
                QMessageBox QPushButton:hover { background-color: #0069d9; }
            """)
            msg_box.show()
            if error_type == 'quota_exceeded':
                logger.info(f"[EVENT QUEUE] Quota exceeded for {provider} - switching to Kokoro automatically")
                self._handle_quota_exceeded_fallback()

    def _on_player_safety_timeout(self):
        """Fallback: hide player if playback_finished was never received (e.g. agent crash)."""
        self._tts_active_sessions = 0
        if hasattr(self, '_tts_player_generation'):
            self._tts_player_generation += 1
        if hasattr(self, 'player_window') and self.player_window and self._player_is_on_screen():
            logger.warning("[EVENT QUEUE] Player safety timeout (5 min) - hiding player (playback_finished never received)")
            self._hide_player_window_immediate("player_safety_timeout")

    def _on_tts_non_interrupt_fallback_timeout(self):
        """Fallback close for missing playback_finished on non-interrupt utterances."""
        if self._tts_pending_non_interrupt_closes <= 0:
            return

        self._tts_pending_non_interrupt_closes = max(0, self._tts_pending_non_interrupt_closes - 1)
        if self._tts_active_sessions > 0:
            self._tts_active_sessions = max(0, self._tts_active_sessions - 1)
        if self._tts_active_sessions <= 0 and hasattr(self, '_tts_player_generation'):
            self._tts_player_generation += 1
        logger.warning(
            "[EVENT QUEUE] Missing playback_finished after non-interrupt tts_stopped - fallback closing one session (active=%d pending=%d)",
            self._tts_active_sessions,
            self._tts_pending_non_interrupt_closes,
        )
        self._close_player_if_tts_complete("tts_non_interrupt_fallback")
        if self._tts_pending_non_interrupt_closes > 0 and hasattr(self, '_tts_non_interrupt_fallback_timer'):
            # Drain additional missing completions conservatively.
            self._tts_non_interrupt_fallback_timer.start(2500)

    def _evt_tts_level(self, data: dict) -> None:
        """Drive the player's waveform from the TTS output RMS tap."""
        if getattr(self, '_tts_active_sessions', 0) <= 0:
            return
        player = getattr(self, 'player_window', None)
        wave = getattr(player, 'voice_wave', None) if player is not None else None
        if wave is None or not callable(getattr(wave, 'push_levels', None)):
            return
        levels = data.get('levels') if isinstance(data, dict) else None
        if not levels:
            return
        if bands := data.get('bands'):
            wave.push_levels(levels, bands)
        else:
            wave.push_levels(levels)

    def _emit_player_signal_if_tts_active(self, generation: int, action: str):
        """Drop delayed player callbacks once playback has already ended."""
        if generation != getattr(self, '_tts_player_generation', 0) or getattr(self, '_tts_active_sessions', 0) <= 0:
            logger.debug(
                "[EVENT QUEUE] Dropped stale player_%s callback (generation=%s current=%s active=%s)",
                action,
                generation,
                getattr(self, '_tts_player_generation', 0),
                getattr(self, '_tts_active_sessions', 0),
            )
            return
        oracle = getattr(self, 'oracle_window', None)
        oracle_visible = getattr(oracle, 'oracle_visible', None) if oracle is not None else None
        if oracle is not None and oracle_visible is None:
            oracle_visible = oracle.isVisible()
        if oracle is not None and not bool(oracle_visible):
            logger.info(
                "[EVENT QUEUE] Suppressed player_%s because the Oracle/avatar is hidden",
                action,
            )
            return
        wants_player = self._skin_wants_voice_player()
        logger.debug(
            "[EVENT QUEUE] player_%s gate: wants=%s skin=%s",
            action,
            wants_player,
            getattr(getattr(getattr(self, 'oracle_window', None), '_skin_config', None), 'name', '?'),
        )
        if not wants_player:
            logger.warning(
                "[EVENT QUEUE] Suppressed player_%s: the active skin has the voice player switched off",
                action,
            )
            return
        if action == "show":
            signal_manager.show_player_window.emit()
        elif action == "play":
            signal_manager.player_play.emit()

    def _show_player_now(self, reason: str) -> None:
        """Open the pill immediately for an utterance that is already playing."""
        oracle = getattr(self, 'oracle_window', None)
        if oracle is not None:
            position = getattr(oracle, 'position_player_window', None)
            if callable(position):
                position()
            visible = getattr(oracle, 'oracle_visible', None)
            if visible is None:
                visible = oracle.isVisible()
            if not bool(visible):
                logger.info("[EVENT QUEUE] Not opening player (%s): avatar hidden", reason)
                return
        signal_manager.show_player_window.emit()
        signal_manager.player_play.emit()
        logger.info("[EVENT QUEUE] Opened player mid-utterance (%s)", reason)

    def _on_skin_config_updated_live(self, skin_folder: str) -> None:
        """Apply the skin's voice-player switch to a reply already playing.

        Toggling the switch in Settings > Skins takes effect immediately: on
        while the oracle is speaking opens the pill for that same utterance, off
        closes it rather than leaving it up until playback ends.
        """
        if getattr(self, '_tts_active_sessions', 0) <= 0:
            return
        wants = self._skin_wants_voice_player()
        on_screen = self._player_is_on_screen()
        if wants and not on_screen:
            self._show_player_now("skin_voice_player_on")
        elif not wants and on_screen:
            self._hide_player_window_immediate("skin_voice_player_off")
        else:
            logger.debug(
                "[EVENT QUEUE] Voice player switch changed mid-utterance (wants=%s visible=%s): nothing to do",
                wants,
                on_screen,
            )

    def _skin_wants_voice_player(self) -> bool:
        """True when the active skin opted in to the voice player pill.

        Per-skin switch, stored as ``events.tts_response.show_player`` in the
        skin config and exposed next to the other switches in Settings > Skins.
        Defaults to off: only the skins that ask for it show the pill.
        """
        oracle = getattr(self, 'oracle_window', None)
        config = getattr(oracle, '_skin_config', None) if oracle is not None else None
        if config is None:
            # No skin loaded yet: keep the player available rather than losing it.
            return True
        events = getattr(config, 'events', None) or {}
        response = events.get('tts_response') or events.get('talking')
        if response is None:
            return False
        return bool(getattr(response, 'show_player', False))

    def _set_oracle_talking(self, active: bool, reason: str) -> None:
        """Keep the avatar talking state aligned with audible TTS playback."""
        oracle = getattr(self, 'oracle_window', None)
        if oracle is None:
            return
        set_hidden_tts_active = getattr(oracle, 'set_hidden_tts_active', None)
        if callable(set_hidden_tts_active):
            set_hidden_tts_active(active)
        dispatcher = getattr(oracle, '_event_dispatcher', None)
        if dispatcher is None:
            return
        if active:
            oracle_visible = getattr(oracle, 'oracle_visible', None)
            if oracle_visible is None:
                oracle_visible = oracle.isVisible()
            if not bool(oracle_visible):
                logger.info("[EVENT QUEUE] Suppressed talking state because the Oracle/avatar is hidden")
                return
            dispatcher.fire_hook("talking", trigger=f"events:{reason}")
            return
        dispatcher.revert_hook("talking", trigger=f"events:{reason}")
        bubble = getattr(oracle, '_chat_bubble', None)
        if bubble is not None:
            bubble.hide_bubble()

    def _player_is_on_screen(self) -> bool:
        """True when the desktop player is visible or stuck in a fade-out."""
        player = getattr(self, 'player_window', None)
        if not player:
            return False
        if hasattr(player, 'is_on_screen'):
            return bool(player.is_on_screen())
        return bool(player.isVisible())

    def _hide_player_window_immediate(self, reason: str) -> None:
        """Hide the desktop player without fade guards."""
        player = getattr(self, 'player_window', None)
        if player and hasattr(player, 'hide_window_immediate'):
            player.hide_window_immediate()
        else:
            signal_manager.player_stop.emit()
            signal_manager.emit_hide_player_window()
        logger.info("[EVENT QUEUE] Hid player window (%s)", reason)

    def _close_player_if_tts_complete(self, reason: str):
        """Close player when no active TTS sessions remain."""
        player_on_screen = self._player_is_on_screen()
        if self._tts_active_sessions != 0:
            if not player_on_screen:
                return
            logger.warning(
                "[EVENT QUEUE] Force-closing visible player with active_sessions=%d (%s)",
                self._tts_active_sessions,
                reason,
            )
            self._tts_active_sessions = 0
            self._tts_pending_non_interrupt_closes = 0
        if player_on_screen:
            self._hide_player_window_immediate(reason)
        else:
            logger.info("[EVENT QUEUE] Player not on screen (%s)", reason)

        self._set_oracle_talking(False, reason)

        # Defensive: if oracle is still in 'thinking' after playback is done,
        # force it back to idle so skin state cannot stick.
        try:
            if hasattr(self, 'oracle_window') and self.oracle_window and hasattr(self.oracle_window, '_event_dispatcher'):
                dispatcher = self.oracle_window._event_dispatcher
                if dispatcher and dispatcher.get_current_hook() == "thinking":
                    dispatcher.force_idle("events:player_close_thinking_guard")
                self._force_oracle_idle_if_ptt_stale(f"player_close:{reason}")
        except Exception:
            logger.debug("[EVENT QUEUE] Failed to apply idle-reset guard after %s", reason, exc_info=True)

    # ------------------------------------------------------------------
    # Voice listening state
    # ------------------------------------------------------------------

    def _evt_voice_listening(self, data):
        enabled = data.get('enabled', True)
        logger.info(f"[EVENT QUEUE] Received voice_set_is_listening event: {enabled}")
        signal_manager.voice_set_is_listening.emit(enabled)
        if hasattr(self, 'oracle_window') and self.oracle_window:
            if enabled:
                self.oracle_window.enable_tray()
            else:
                self.oracle_window.disable_tray()
        else:
            logger.warning("[EVENT QUEUE] valid oracle_window not found, cannot update UI")

    # ------------------------------------------------------------------
    # Oracle
    # ------------------------------------------------------------------

    def _evt_oracle(self, event, data):
        if event == 'oracle_change':
            filename = data.get('filename')
            if filename:
                from distr.core.services.settings_service import update_oracle_skin
                update_oracle_skin(filename)
            else:
                logger.warning(f"[EVENT QUEUE] oracle_change event missing filename: {data}")
        elif event == 'change_oracle':
            signal_manager.change_oracle.emit()
        elif event == 'change_oracle_previous':
            signal_manager.change_oracle_previous.emit()
        elif event == 'hide_oracle':
            signal_manager.hide_oracle.emit()
        elif event == 'show_oracle':
            signal_manager.show_oracle.emit()

    # ------------------------------------------------------------------
    # Chat lifecycle
    # ------------------------------------------------------------------

    def _evt_chat_lifecycle(self, event, data):
        if event == 'chat_created':
            signal_manager.chat_created.emit(data.get('chat_id'))
        elif event == 'chat_updated':
            signal_manager.chat_updated.emit(data.get('chat_id'))
        elif event == 'chat_deleted':
            signal_manager.chat_deleted.emit(data.get('chat_id'))
        elif event == 'current_chat_changed':
            chat_id = data.get('chat_id')
            try:
                self._suppress_current_chat_relay = True
                signal_manager.current_chat_changed.emit(chat_id)
            finally:
                self._suppress_current_chat_relay = False
        elif event == 'model_hot_reload':
            provider = data.get('provider', 'OpenAI')
            model_name = data.get('model_name', '')
            chat_id = data.get('chat_id')
            logger.info(f"[EVENT QUEUE] Received model_hot_reload from agent: provider={provider}, model_name={model_name}, chat_id={chat_id}")
            self._send_command_to_agent('hot_swap_llm', {
                'provider': provider or 'Ollama',
                'model_name': model_name or '',
                'chat_id': chat_id,
            })
        elif event == 'load_chat':
            logger.info(f"[EVENT QUEUE] Received load_chat event: {data.get('chat_id')} (web chat uses API; no GUI to load)")

    # ------------------------------------------------------------------
    # Chat stream
    # ------------------------------------------------------------------

    def _evt_chat_stream(self, event, data):
        if event == 'chat_stream_started':
            # Dedup: reset finished flag when a new stream starts
            self._last_stream_finished_chat_id = None
            signal_manager.chat_stream_started.emit(data.get('chat_id'))
        elif event == 'chat_stream_token':
            signal_manager.chat_stream_token.emit(data.get('token'))
        elif event == 'chat_stream_finished':
            chat_id = data.get('chat_id')
            response_text = data.get('response_text')
            self._last_stream_response_text = response_text
            cleanup_only = response_text == '' and getattr(self, '_web_stream_chat_id', None) is None
            # Do not time-dedupe stream_finished: interrupt cleanup often fires within 2s of
            # normal completion; dropping it leaves the web UI stuck on the streaming bubble.
            signal_manager.chat_stream_finished.emit(chat_id)
            if cleanup_only:
                logger.debug(
                    "[EVENT QUEUE] Stream cleanup finished with no active web stream; "
                    "skipping Oracle/backend side effects (chat_id=%s)",
                    chat_id,
                )
                return
            try:
                from distr.core.kanban.ticket_context_notes import maybe_capture_orchestrator_turn

                maybe_capture_orchestrator_turn(chat_id, response_text)
            except Exception:
                pass
            self._force_oracle_idle_if_ptt_stale("chat_stream_finished")
        elif event == 'transcription_progress':
            _tcid = data.get('chat_id')
            if _tcid is None:
                return
            signal_manager.transcription_progress.emit(
                int(_tcid),
                data.get('status_text') or '',
                bool(data.get('done')),
                bool(data.get('clear_live_preview')),
                bool(data.get('discard_live_preview')),
            )
        elif event == 'chat_stream_error':
            error = data.get('error')
            chat_id = data.get('chat_id')
            signal_manager.chat_stream_error.emit(error)
        elif event == 'typing_indicator_changed':
            show = data.get('show')
            # Dedup: skip duplicate typing_indicator_changed with same value within 1s
            dedup_key = ('typing_indicator_changed', show)
            now = time.time()
            last_time = self._event_dedup_cache.get(dedup_key, 0)
            if now - last_time < 1.0:
                logger.debug("[EVENT QUEUE] Dedup: skipping duplicate typing_indicator_changed show=%s", show)
                return
            self._event_dedup_cache[dedup_key] = now
            signal_manager.typing_indicator_changed.emit(show)
            # Also stop the Telegram typing loop when typing indicator is turned off
            if not show and hasattr(self, 'telegram_manager') and self.telegram_manager:
                try:
                    self.telegram_manager._stop_typing_loop()
                except Exception:
                    pass
        elif event == 'tool_executed':
            try:
                signal_manager.tool_executed.emit(data)
            except Exception:
                logger.debug("tool_executed relay failed", exc_info=True)
        elif event == 'chat_message_added':
            signal_manager.chat_message_added.emit(
                data.get('chat_id'),
                data.get('role'),
                data.get('content'),
                data.get('chat_row_id'),
            )

    # ------------------------------------------------------------------
    # Actions (recording, playback, naming)
    # ------------------------------------------------------------------

    def _evt_actions(self, event, data):
        if event == 'action_created':
            action_id = data.get('id')
            title = data.get('title', '')
            logger.info(f"[EVENT QUEUE] Received action_created event: id={action_id}, title='{title}'")
            signal_manager.action_created.emit(action_id)
            try:
                from distr.gui.web.workflow_events import increment_workflow_updated
                increment_workflow_updated()
            except Exception:
                pass
        elif event == 'start_action_recording':
            action_id = data.get('action_id')
            if action_id:
                signal_manager.start_action_recording_with_id.emit(action_id)
            else:
                signal_manager.start_action_recording.emit()
        elif event == 'stop_action_recording':
            signal_manager.stop_action_recording.emit()
        elif event == 'play_action_by_name':
            action_name = data.get('action_name')
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                self.action_playback_service.play_action_by_name(action_name)
            else:
                logger.error("[EVENT QUEUE] Action playback service not available")
        elif event == 'stop_action':
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                self.action_playback_service.stop_action()
            else:
                logger.error("[EVENT QUEUE] Action playback service not available")
        elif event == 'send_text_input':
            text = data.get('text', '')
            logger.info(f"[EVENT QUEUE] Received send_text_input event: {text[:50]}...")
            signal_manager.send_text_input.emit(text, False, None, None)
        elif event == 'speak_text_directly':
            text = data.get('text', '')
            logger.info(f"[EVENT QUEUE] Received speak_text_directly event: {text}")
            if str(data.get("speech_source") or "").startswith("background:") and not data.get("_turn_gate_released"):
                from distr.core.speech_turn_gate import submit_background
                submit_background(self, data)
            else:
                self._send_command_to_agent('speak_text_directly', data)
        elif event == 'speak_on_desktop':
            text = data.get('text', '')
            logger.info(f"[EVENT QUEUE] Received speak_on_desktop event: {text}")
            signal_manager.speak_text_directly.emit(text)
        elif event == 'transcription_for_action_name':
            text = data.get('text', '').strip()
            if hasattr(self, 'recorder_host') and self.recorder_host:
                waiting_id = getattr(self.recorder_host, 'waiting_for_action_name_id', None)
                if waiting_id and text:
                    logger.info(f"[EVENT QUEUE] Using transcription '{text}' as name for action {waiting_id}")
                    signal_manager.set_action_name.emit(waiting_id, text)
                    return
        elif event == 'set_action_name':
            action_id = data.get('action_id')
            name = data.get('name', '')
            if action_id and name:
                signal_manager.set_action_name.emit(action_id, name)

    # ------------------------------------------------------------------
    # Workflow feedback events
    # ------------------------------------------------------------------

    def _evt_step_waiting_for_feedback(self, data):
        """Handle a step entering the waiting-for-feedback state.

        Emits the ``step_waiting_for_feedback`` signal so the main agent
        (TTS / voice) can speak the result to the user and gather input.
        """
        step_id = data.get('step_id')
        workflow_id = data.get('workflow_id')
        run_id = data.get('run_id')
        result = data.get('result', '')

        if step_id is None or workflow_id is None or run_id is None:
            logger.warning(
                "step_waiting_for_feedback event missing required fields: %s", data,
            )
            return

        try:
            signal_manager.step_waiting_for_feedback.emit(
                step_id, workflow_id, run_id, result,
            )
            logger.info(
                "[EVENT QUEUE] Emitted step_waiting_for_feedback for step %d, "
                "workflow %d, run %d",
                step_id, workflow_id, run_id,
            )
        except Exception as e:
            logger.error(
                "Failed to emit step_waiting_for_feedback: %s", e, exc_info=True,
            )

    # ------------------------------------------------------------------
    # Telegram transcription
    # ------------------------------------------------------------------

    def _evt_telegram_transcription(self, data):
        request_id = data.get('request_id')
        success = data.get('success', False)
        transcript = data.get('transcript')
        error = data.get('error')
        input_type = data.get('input_type', 'voice')
        request_id_str = str(request_id or "")

        # Generic in-app STT callbacks (e.g., WhatsApp/media transcription via agent STT service).
        if hasattr(self, '_pending_stt_callbacks'):
            cb = self._pending_stt_callbacks.pop(request_id, None)
            if cb:
                result_event, result_holder = cb
                result_holder['transcript'] = transcript if success else None
                result_holder['error'] = error
                result_event.set()
                return

        # Check if this is a pending remote UI voice transcription
        if hasattr(self, 'telegram_manager') and self.telegram_manager:
            if hasattr(self.telegram_manager, '_pending_voice_callbacks'):
                cb = self.telegram_manager._pending_voice_callbacks.pop(request_id, None)
                if cb:
                    result_event, result_holder = cb
                    result_holder['transcript'] = transcript if success else None
                    result_holder['error'] = error
                    result_event.set()
                    return  # Don't process as normal Telegram transcription

        # Non-Telegram STT flows (e.g., WhatsApp/media helper transcription) use
        # file_stt_* request IDs. If their callback already timed out/cleared,
        # the late result must not be routed into Telegram agent input.
        if request_id_str.startswith("file_stt_"):
            logger.info(
                "[EVENT QUEUE] ⏭️ Ignoring stale non-Telegram transcription result "
                "(request_id: %s, success=%s)",
                request_id,
                success,
            )
            return

        if success and transcript:
            logger.info("[EVENT QUEUE] ✅ Telegram voice transcription successful (request_id: %s): '%s'", request_id, transcript[:200])
            try:
                threading.current_thread().telegram_request = True
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    try:
                        from distr.core.workflow.interactions import (
                            handle_telegram_workflow_reply,
                            workflow_reply_message,
                        )

                        telegram_chat_id = getattr(self.telegram_manager, "telegram_user_id", None)
                        workflow_reply = handle_telegram_workflow_reply(
                            str(transcript),
                            chat_id=telegram_chat_id,
                            resolver_id=str(telegram_chat_id or ""),
                            source="telegram_voice",
                            background=True,
                        )
                        if workflow_reply:
                            self.telegram_manager._stop_typing_loop()
                            if not workflow_reply.get("idempotent"):
                                self.telegram_manager.send_to_telegram(
                                    workflow_reply_message(workflow_reply, voice=True)
                                )
                            return
                    except Exception:
                        logger.exception("[Telegram] Voice workflow interaction routing failed")
                # Route through the batch buffer so input_type="voice" is
                # propagated to _flush_telegram_batch → _current_input_type,
                # which downstream consumers read to decide text vs voice response.
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._enqueue_telegram_batch(
                        str(transcript),
                        input_type=input_type,
                        source_message_id=data.get('source_message_id'),
                    )
                else:
                    # Same agent path as batched Telegram; no thread id when manager absent (no mapping persist).
                    from distr.core.integrations.bus import get_integration_message_bus

                    get_integration_message_bus().deliver_telegram_user_input(
                        text=str(transcript),
                        image_path=None,
                        telegram_chat_id=None,
                        speak=None,
                        input_type=input_type,
                    )
                logger.info("[EVENT QUEUE] 📤 Forwarded Telegram voice transcription to agent (input_type=%s): '%s'", input_type, transcript[:100])
            except Exception as e:
                logger.error("[EVENT QUEUE] ❌ Failed to forward Telegram transcription to agent: %s", e, exc_info=True)
                try:
                    if hasattr(self, 'telegram_manager') and self.telegram_manager:
                        self.telegram_manager._stop_typing_loop()
                        self.telegram_manager.send_to_telegram(
                            "⚠️ I transcribed that voice note, but couldn't hand it to the agent. Please try once more."
                        )
                except Exception as notify_error:
                    logger.error(
                        "[EVENT QUEUE] ❌ Failed to notify Telegram transcription handoff failure: %s",
                        notify_error,
                        exc_info=True,
                    )
        else:
            logger.warning("[EVENT QUEUE] ❌ Telegram voice transcription failed (request_id: %s): %s", request_id, error)
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._stop_typing_loop()
                    self.telegram_manager.send_to_telegram(
                        "⚠️ I couldn't transcribe that voice note. Please try resending it or send it as text."
                    )
            except Exception as e:
                logger.error("[EVENT QUEUE] ❌ Failed to notify Telegram transcription failure: %s", e, exc_info=True)

    # ------------------------------------------------------------------
    # send_to_telegram  (the largest single handler)
    # ------------------------------------------------------------------

    def _evt_send_to_telegram(self, data):
        text = data.get('text', '')
        is_done = data.get('is_done', False)
        provider = data.get('provider', '')
        analyzed_image_path = data.get('analyzed_image_path')

        logger.info(f"[EVENT QUEUE] Received send_to_telegram event: text='{text[:50]}...', is_done={is_done}, provider={provider}, analyzed_image={analyzed_image_path}")

        has_telegram_manager = hasattr(self, 'telegram_manager')
        telegram_connected = has_telegram_manager and self.telegram_manager.is_connected() if has_telegram_manager else False

        remote_ctx = None
        if has_telegram_manager and self.telegram_manager:
            from distr.core.integrations.telegram.remote_tts_delivery import (
                resolve_remote_delivery_context,
            )
            from distr.core.agent.services.tts.outbound_voice import is_voice_delivery_provider

            # Peek only: the remote worker consumes the context once delivery succeeds.
            remote_ctx = resolve_remote_delivery_context(
                self.telegram_manager,
                data,
                consume_pending=False,
            )

        force_telegram = bool(data.get("force_telegram_delivery"))
        explicit_text_notification = bool(
            data.get("explicit_notification_intent") and str(text or "").strip()
        )
        origin_surface = str(data.get("origin_surface") or "").strip().lower()
        telegram_delivery_allowed = (
            force_telegram or origin_surface in {"", "telegram"}
        )
        telegram_chat_voice_reply = (
            str(data.get("input_type") or "").strip().lower() == "voice"
            and origin_surface != "remote"
        )
        if (
            remote_ctx
            and origin_surface in {"", "remote"}
            and is_voice_delivery_provider(provider)
            and has_telegram_manager
            and not force_telegram
            and not telegram_chat_voice_reply
        ):
            # A remote-app reply goes to the remote app even while the relay
            # reconnects; the worker waits and retries instead of dropping it.
            app_ref = self

            def send_to_remote_thread():
                try:
                    app_ref._send_to_remote_worker(data, remote_ctx)
                except Exception as e:
                    logger.error(f"Error in send_to_remote thread: {e}", exc_info=True)

            threading.Thread(target=send_to_remote_thread, daemon=True, name="SendToRemoteApp").start()
            return
        if remote_ctx and not data.get("explicit_notification_intent"):
            # Not delivered to the remote app: release its context as before.
            from distr.core.integrations.telegram.remote_tts_delivery import consume_remote_context

            consume_remote_context(self.telegram_manager, remote_ctx.get("request_id"))
        if (
            telegram_delivery_allowed
            and (
                is_voice_delivery_provider(provider)
                or data.get('input_type') == 'text'
                or explicit_text_notification
            )
            and has_telegram_manager
        ):
            # Capture self reference for thread
            if not telegram_connected:
                logger.warning("[EVENT QUEUE] Telegram not connected; queuing outbound response for reconnect")
            app_ref = self

            def send_to_telegram_thread():
                try:
                    app_ref._send_to_telegram_worker(data)
                except Exception as e:
                    logger.error(f"Error in send_to_telegram thread: {e}", exc_info=True)

            threading.Thread(target=send_to_telegram_thread, daemon=True, name="SendToTelegram").start()
        else:
            if data.get('input_type') == 'text' and not has_telegram_manager:
                logger.warning("[EVENT QUEUE] ⚠️ Ignoring plain-text send_to_telegram (Telegram manager not available)")
            elif (
                not is_voice_delivery_provider(provider)
                and data.get('input_type') != 'text'
                and not explicit_text_notification
            ):
                logger.warning(f"[EVENT QUEUE] ⚠️ Ignoring send_to_telegram (provider={provider}, not a voice provider)")
            elif not has_telegram_manager:
                logger.warning("[EVENT QUEUE] ⚠️ Ignoring send_to_telegram (Telegram manager not available)")
            elif not telegram_connected:
                logger.warning(f"[EVENT QUEUE] ⚠️ Telegram unavailable for send_to_telegram (manager exists: {has_telegram_manager})")

    def _evt_send_to_remote(self, data):
        """Deliver proactive or routed notifications to the remote web app with Ogg TTS."""
        from distr.core.agent.services.tts.outbound_voice import (
            is_voice_delivery_provider,
            voice_delivery_provider_for_event,
        )

        if not data.get("_turn_gate_released") and data.get("speech_source") != "user_requested":
            from distr.core.speech_turn_gate import submit_background
            submit_background(self, {**data, "speech_source": data.get("speech_source") or "background:remote_notification"})
            return
        text = (data.get("text") or "").strip()
        provider = (data.get("provider") or voice_delivery_provider_for_event()).strip()
        if not text:
            return
        if not is_voice_delivery_provider(provider):
            logger.warning("[EVENT QUEUE] Ignoring send_to_remote (provider=%s)", provider)
            return
        if not hasattr(self, "telegram_manager") or not self.telegram_manager:
            logger.warning("[EVENT QUEUE] Ignoring send_to_remote (Telegram manager not available)")
            return
        # No relay-connected gate here: the remote worker waits out reconnects.

        from distr.core.integrations.telegram.remote_tts_delivery import (
            is_remote_delivery_available,
            resolve_remote_delivery_context,
        )

        if not is_remote_delivery_available(self.telegram_manager):
            logger.info("[EVENT QUEUE] Remote delivery unavailable; falling back to Telegram worker")
            if not str(data.get("speech_source") or "").startswith("background:"):
                self._evt_send_to_telegram({**data, "provider": provider})
            return

        remote_ctx = resolve_remote_delivery_context(
            self.telegram_manager,
            data,
            consume_pending=False,
        )
        if not remote_ctx:
            if not str(data.get("speech_source") or "").startswith("background:"):
                self._evt_send_to_telegram({**data, "provider": provider})
            return

        app_ref = self

        def send_to_remote_thread():
            try:
                app_ref._send_to_remote_worker(data, remote_ctx)
            except Exception as exc:
                logger.error("Error in send_to_remote thread: %s", exc, exc_info=True)

        threading.Thread(target=send_to_remote_thread, daemon=True, name="SendToRemoteProactive").start()

    def _consume_remote_response_context(self):
        """Get and clear one pending remote-app response context, if present."""
        try:
            if not hasattr(self, 'telegram_manager') or not self.telegram_manager:
                return None

            ctx = getattr(self.telegram_manager, '_pending_remote_agent_response', None)
            if not ctx:
                return None

            created_at = float(ctx.get("created_at", 0) or 0)
            age_s = time.time() - created_at if created_at else 0
            if created_at and age_s > 180:
                logger.warning(
                    "[REMOTE TTS] Dropping stale remote context: request_id=%s age=%.1fs",
                    ctx.get("request_id"),
                    age_s,
                )
                setattr(self.telegram_manager, '_pending_remote_agent_response', None)
                return None

            setattr(self.telegram_manager, '_pending_remote_agent_response', None)
            logger.info(
                "[REMOTE TTS] Consumed remote context: request_id=%s source=%s mode=%s",
                ctx.get("request_id"),
                ctx.get("source_command"),
                ctx.get("mode"),
            )
            return ctx
        except Exception:
            logger.exception("[REMOTE TTS] Failed consuming remote context")
            return None

    def _send_to_remote_worker(self, data, remote_ctx):
        """Build and send a remote-app assistant response payload plus Ogg audio stream."""
        from distr.core.integrations.telegram.remote_tts_delivery import deliver_remote_tts

        text = (data.get('text') or '').strip()
        if not text:
            logger.warning(
                "[REMOTE TTS] Empty assistant text for remote response (request_id=%s)",
                remote_ctx.get("request_id"),
            )
            return

        from distr.core.integrations.telegram.remote_tts_delivery import deliver_remote_with_retry

        self._record_remote_reply_context(data, text, channel="remote")
        deliver_remote_with_retry(
            self.telegram_manager,
            lambda: deliver_remote_tts(
                self.telegram_manager,
                text,
                remote_ctx,
                generate_tts=self._telegram_generate_tts,
                convert_wav_to_ogg=self._convert_wav_to_ogg,
                cleanup_files=self._telegram_cleanup_temp_files,
                send_text_first=True,
                open_pcm_stream=self._remote_open_pcm_stream,
            ),
            str(remote_ctx.get("request_id") or ""),
        )

    @staticmethod
    def _remote_open_pcm_stream(spoken_text: str):
        """Open a live PCM stream for the active voice (None when streaming is off)."""
        from distr.core.agent.services.tts.remote_stream import open_current_voice_pcm_stream

        return open_current_voice_pcm_stream(spoken_text)

    def _record_remote_reply_context(self, data: dict, outbound_text: str, *, channel: str) -> None:
        try:
            thread_id = None
            if data.get("thread_id"):
                thread_id = str(data.get("thread_id"))
            elif data.get("chat_id"):
                thread_id = str(data.get("chat_id"))
            else:
                if hasattr(self, "telegram_manager") and self.telegram_manager:
                    try:
                        from distr.core.integrations.bus import get_integration_message_bus

                        current_chat_id = self._integration_reply_chat_id()
                        if current_chat_id:
                            thread_id = get_integration_message_bus().resolve_thread_id_for_chat(
                                "telegram",
                                int(current_chat_id),
                            )
                    except Exception:
                        thread_id = None
                if not thread_id and hasattr(self, "telegram_manager") and self.telegram_manager:
                    telegram_user_id = getattr(self.telegram_manager, "telegram_user_id", None)
                    if telegram_user_id:
                        try:
                            thread_id = str(int(telegram_user_id))
                        except (TypeError, ValueError):
                            thread_id = str(telegram_user_id)

            record_remote_reply_context(
                platform="telegram",
                channel=channel,
                thread_id=thread_id,
                workflow_id=data.get("workflow_id"),
                run_id=data.get("run_id"),
                step_id=data.get("step_id"),
                ticket_id=data.get("ticket_id"),
                board_id=data.get("board_id"),
                project_id=data.get("project_id"),
                execution_session_id=data.get("execution_session_id"),
                ticket_title=str(data.get("ticket_title") or data.get("engagement_ticket_title") or ""),
                workflow_title=str(data.get("workflow_title") or data.get("engagement_workflow_title") or ""),
                step_title=str(data.get("step_title") or data.get("engagement_step_title") or ""),
                state_fingerprint=str(data.get("state_fingerprint") or data.get("engagement_state_fingerprint") or ""),
                outbound_text=outbound_text or str(data.get("text") or data.get("voice_note_message") or ""),
                metadata={
                    "engagement_kind": data.get("engagement_kind"),
                    "engagement_source": data.get("engagement_source"),
                    "engagement_priority": data.get("engagement_priority"),
                    "requires_response": bool(data.get("requires_response")),
                    "engagement_goal_hint": data.get("engagement_goal_hint"),
                    "input_type": data.get("input_type"),
                    "provider": data.get("provider"),
                    "thread_id": thread_id,
                },
            )
        except Exception:
            logger.debug("[Telegram] Failed to record remote reply context", exc_info=True)

    def _integration_reply_chat_id(self):
        """Internal chat id for routing connector replies (Discord / Slack)."""
        cm = getattr(self, "chat_manager", None)
        if cm is not None:
            try:
                cid = cm.get_current_chat()
                if cid is not None:
                    return int(cid)
            except Exception:
                logger.debug(
                    "integration reply: chat_manager.get_current_chat failed",
                    exc_info=True,
                )
        try:
            settings = load_settings_from_db()
            raw = settings.get("agent_current_chat_id")
            return int(raw) if raw is not None else None
        except Exception:
            return None

    def _try_route_integration_text_reply(self, text_to_send, data: dict) -> bool:
        """If this chat maps to Discord or Slack, enqueue text and skip Telegram."""
        from distr.core.agent.services.tts.outbound_voice import is_voice_delivery_provider

        if not text_to_send or not str(text_to_send).strip():
            return False
        provider = (data.get("provider") or "").strip()
        if not is_voice_delivery_provider(provider):
            return False
        chat_id = self._integration_reply_chat_id()
        if chat_id is None:
            return False

        from distr.core.integrations.bus import get_integration_message_bus
        from distr.core.integrations.outbound_state import get_discord_outbound_queue, get_slack_outbound_queue

        bus = get_integration_message_bus()
        body = str(text_to_send).strip()
        if len(body) > 40000:
            body = body[:40000]

        for platform, qgetter in (
            ("discord", get_discord_outbound_queue),
            ("slack", get_slack_outbound_queue),
        ):
            tid = bus.resolve_thread_id_for_chat(platform, chat_id)
            if not tid:
                continue
            q = qgetter()
            ok = q.push({"channel_id": tid, "text": body})
            if ok:
                logger.info(
                    "[INTEGRATION] Routed assistant text to %s thread=%s chat_id=%s",
                    platform,
                    tid,
                    chat_id,
                )
                return True
            logger.warning(
                "[INTEGRATION] %s outbound queue full — falling through to Telegram",
                platform,
            )
        return False

    # ---- worker (runs in thread) ----

    def _send_to_telegram_worker(self, data):
        """Heavy lifting for send_to_telegram — runs in a background thread."""
        if data.get("reply_markup"):
            # Telegram relay/media delivery can legally accept a keyboard on a
            # voice payload, but clients and relay versions do not render that
            # combination consistently. An actionable prompt must therefore be
            # a visible text message with its controls; TTS must never replace
            # the exact question or make its buttons disappear.
            data = dict(data)
            data["input_type"] = "text"
            data["allow_voice"] = False
        # Inject input_type from telegram_manager if not already in event data.
        # The LLM service / TTS emitters don't have access to the manager, so
        # the event dict may arrive without input_type.  We read it here once
        # before any downstream logic needs it.
        if 'input_type' not in data:
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    data['input_type'] = getattr(
                        self.telegram_manager, '_current_input_type', 'voice'
                    )
            except Exception:
                pass  # leave default in _telegram_prepare_llm_response

        text = data.get('text', '')
        is_done = data.get('is_done', False)
        analyzed_image_path = data.get('analyzed_image_path')
        audio_path_from_event = data.get('audio_file_path')
        screenshot_path_from_event = data.get('screenshot_path')
        policy_text = (text or data.get('voice_note_message') or '').strip()
        if policy_text and not data.get('bypass_engagement_policy'):
            low_value_status = is_low_value_status_text(policy_text)
            is_remote_link = "/api/remote/" in policy_text
            explicit_notification_intent = bool(
                data.get('explicit_notification_intent')
                or data.get('explicit_user_request')
                or data.get('notify_user')
                or data.get('requires_response')
                or data.get('engagement_priority') in ('high', 'urgent')
                or is_remote_link
            )
            engagement_kind = (
                data.get('engagement_kind')
                or ('remote_link' if is_remote_link else None)
                or ('status_update' if low_value_status else 'telegram_response')
            )
            if low_value_status and not explicit_notification_intent:
                engagement_kind = 'status_update'
            state_fingerprint = (
                data.get('state_fingerprint')
                or data.get('engagement_state_fingerprint')
                or self._telegram_engagement_state_fingerprint(policy_text)
            )
            decision = HumanEngagementService(
                telegram_manager=getattr(self, 'telegram_manager', None),
            ).decide(EngagementIntent(
                source=data.get('engagement_source') or 'app_events',
                surface='telegram',
                kind=engagement_kind,
                priority=data.get('engagement_priority') or ('low' if low_value_status else 'normal'),
                subject_type=data.get('engagement_subject_type') or ('status' if low_value_status else 'telegram_response'),
                subject_id=str(
                    data.get('engagement_subject_id')
                    or data.get('run_id')
                    or data.get('workflow_id')
                    or data.get('chat_id')
                    or 'telegram'
                ),
                state_fingerprint=str(state_fingerprint),
                body=policy_text,
                voice_body=policy_text,
                requires_response=bool(data.get('requires_response')),
                explicit_notification_intent=explicit_notification_intent,
                allow_voice=bool(data.get('allow_voice', True)) and not low_value_status and not is_remote_link,
                workflow_id=data.get('workflow_id'),
                run_id=data.get('run_id'),
                step_id=data.get('step_id'),
                project_id=data.get('project_id'),
                execution_session_id=data.get('execution_session_id'),
                thread_id=str(data.get('thread_id') or data.get('chat_id') or ''),
            ))
            if not decision.should_send:
                logger.info("[Telegram] Engagement policy suppressed send_to_telegram: %s", decision.suppress_reason)
                self._telegram_cleanup_temp_files(
                    Path(audio_path_from_event) if audio_path_from_event and os.path.exists(audio_path_from_event) else None,
                    Path(screenshot_path_from_event) if screenshot_path_from_event and os.path.exists(screenshot_path_from_event) else None,
                    analyzed_image_path,
                )
                return
            if decision.format == 'text' and decision.final_text:
                text = decision.final_text
                data['input_type'] = 'text'
            elif decision.final_voice_text:
                text = decision.final_voice_text

        audio_file = None
        screenshot_file = None
        text_to_send = None

        # Pre-existing audio from event
        if audio_path_from_event and os.path.exists(audio_path_from_event):
            audio_file = Path(audio_path_from_event)
            logger.info(f"[Telegram] 🎵 Using audio_path from event: {audio_path_from_event}")
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._start_typing_loop("record_voice")
            except Exception:
                pass

        # Pre-existing screenshot from event
        if screenshot_path_from_event and os.path.exists(screenshot_path_from_event):
            screenshot_file = Path(screenshot_path_from_event)
            logger.info(f"[Telegram] 📸 Using screenshot_path from event (tool file): {screenshot_path_from_event}")

        if is_done:
            text_to_send, audio_file, screenshot_file = self._telegram_prepare_done_response(
                data, text, audio_file, screenshot_file, audio_path_from_event,
                screenshot_path_from_event, analyzed_image_path,
            )
        else:
            text_to_send, audio_file, screenshot_file = self._telegram_prepare_llm_response(
                data, text, audio_file, screenshot_file, audio_path_from_event,
                screenshot_path_from_event, analyzed_image_path,
            )

        # Send to Telegram
        if hasattr(self, 'telegram_manager'):
            # Convert WAV to OGG Opus for Telegram (native voice note format, ~95% smaller)
            if audio_file and audio_file.exists() and str(audio_file).endswith('.wav'):
                audio_file = self._convert_wav_to_ogg(audio_file)

            if audio_file:
                logger.info(f"[Telegram] 🎵 Sending with audio_file: {audio_file} (exists: {audio_file.exists() if audio_file else False})")
            if screenshot_file:
                logger.info(f"[Telegram] 📤 Sending with screenshot_file: {screenshot_file} (exists: {screenshot_file.exists() if screenshot_file else False})")
            if not audio_file and not screenshot_file:
                logger.debug("[Telegram] No audio_file or screenshot_file; sending text-only response")

            if text_to_send and self._try_route_integration_text_reply(text_to_send, data):
                self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)
                return

            if not text_to_send and not audio_file and not screenshot_file:
                logger.info("[Telegram] Nothing to send after response preparation; skipping empty Telegram payload")
                self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)
                return

            self.telegram_manager.send_to_telegram(
                text=text_to_send,
                audio_file_path=str(audio_file) if audio_file and audio_file.exists() else None,
                screenshot_path=str(screenshot_file) if screenshot_file and screenshot_file.exists() else None,
                reply_markup=data.get("reply_markup"),
                interaction_token=data.get("interaction_token"),
            )
            self._record_telegram_direct_intake_response(
                text_to_send or data.get("text") or data.get("voice_note_message") or ""
            )
            self._record_remote_reply_context(
                data,
                text_to_send or data.get("text") or data.get("voice_note_message") or "",
                channel="telegram",
            )

        # Cleanup temp files
        self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)

    def _record_telegram_direct_intake_response(self, outbound_text: str) -> bool:
        """Close the durable intake loop for a normal Telegram agent answer."""
        manager = getattr(self, "telegram_manager", None)
        if manager is None:
            return False
        intake_uid = str(getattr(manager, "_pending_work_intake_uid", "") or "").strip()
        thread_id = str(getattr(manager, "_pending_work_intake_thread_id", "") or "").strip()
        response = str(outbound_text or "").strip()
        if not intake_uid or not thread_id or not response:
            return False
        try:
            from distr.core.work_intake import get_work_intake_service

            recorded = get_work_intake_service().record_direct_response(
                source="telegram",
                source_thread_id=thread_id,
                response_text=response,
                intake_uid=intake_uid,
            )
            if recorded:
                manager._pending_work_intake_uid = ""
                manager._pending_work_intake_thread_id = ""
            return bool(recorded)
        except Exception:
            logger.debug("[Telegram] Failed to persist direct intake response", exc_info=True)
            return False

    @staticmethod
    def _telegram_engagement_state_fingerprint(text: str) -> str:
        import hashlib
        import re

        clean = re.sub(r"\s+", " ", str(text or "").strip().lower())
        return hashlib.sha256(clean.encode("utf-8")).hexdigest()

    # ---- "Done" response preparation ----

    def _telegram_prepare_done_response(self, data, text, audio_file, screenshot_file,
                                         audio_path_from_event, screenshot_path_from_event,
                                         analyzed_image_path):
        """Prepare text + screenshot for a 'Done' / tool-completion response."""
        # Skip screenshot if explicitly requested (e.g. speak_on_desktop tool)
        explicit_artifact_intent = bool(
            data.get('explicit_artifact_intent')
            or data.get('explicit_user_request')
            or data.get('allow_artifacts')
        )
        skip_screenshot = data.get('skip_screenshot', False) or not explicit_artifact_intent

        # Voice notes don't need screenshots
        if audio_path_from_event and os.path.exists(audio_path_from_event):
            logger.info("[Telegram] 🎵 Voice note detected - skipping screenshot")
            screenshot_file = None
            skip_screenshot = True

        # Check if file was already sent
        file_already_sent = self._telegram_check_file_already_sent(screenshot_path_from_event)
        if file_already_sent:
            logger.info("[Telegram] ⏭️ Skipping 'Done' message - file already sent")
            return None, None, None  # signals caller to return early

        # Skip screenshot for voice notes
        if audio_path_from_event and os.path.exists(audio_path_from_event):
            screenshot_file = None

        text_to_send = text

        # Resolve screenshot (skip if flagged)
        if skip_screenshot:
            screenshot_file = None
        elif not screenshot_file and screenshot_path_from_event and os.path.exists(screenshot_path_from_event):
            screenshot_file = Path(screenshot_path_from_event)
        elif not screenshot_file and analyzed_image_path and os.path.exists(analyzed_image_path):
            screenshot_file = Path(analyzed_image_path)
        elif not screenshot_file and explicit_artifact_intent:
            screenshot_file = self._telegram_capture_screenshot()

        # Fallback screenshot for Done messages (skip if flagged)
        if not skip_screenshot and (not screenshot_file or not screenshot_file.exists()):
            logger.warning("[Telegram] ⚠️ 'Done' message but no screenshot - attempting fallback capture")
            screenshot_file = self._telegram_capture_screenshot_fallback()

        # Draw cursor marker (skip for generated images)
        if screenshot_file and screenshot_file.exists():
            self._telegram_draw_cursor_if_needed(screenshot_file)

        return text_to_send, audio_file, screenshot_file

    # ---- LLM response preparation ----

    def _telegram_prepare_llm_response(self, data, text, audio_file, screenshot_file,
                                        audio_path_from_event, screenshot_path_from_event,
                                        analyzed_image_path):
        """Prepare audio (voice note) or text for an LLM response."""
        # Read input_type from the event data dict (set by message handler)
        input_type = data.get('input_type', 'voice')

        if data.get('is_voice_note') and audio_file and audio_file.exists():
            logger.info("[Telegram] 🎵 Explicit voice-note event - preserving prebuilt audio")
            return None, audio_file, None

        # Load response format settings from the Settings_Store
        try:
            settings = load_settings_from_db()
            text_only_override, auto_match_mode = load_response_format_settings(settings)
        except Exception:
            # Fallback: auto_match_mode enabled (match input format)
            text_only_override, auto_match_mode = False, True

        response_format = determine_response_format(input_type, text_only_override, auto_match_mode)
        wants_text_response = response_format == "text"

        if wants_text_response:
            logger.info(f"[Telegram] 📝 Sending LLM response as TEXT (input_type={input_type}, text_only_override={text_only_override}, auto_match={auto_match_mode})")
            text_to_send = text
            audio_file = None
        else:
            logger.info(f"[Telegram] 🎤 Sending LLM response: audio only (input_type={input_type}, text_only_override={text_only_override}, auto_match={auto_match_mode})")
            text_to_send = None

        explicit_artifact_intent = bool(
            data.get('explicit_artifact_intent')
            or data.get('explicit_user_request')
            or data.get('allow_artifacts')
        )

        # Include analyzed image if available and explicitly requested
        if explicit_artifact_intent and not screenshot_file and analyzed_image_path and os.path.exists(analyzed_image_path):
            screenshot_file = Path(analyzed_image_path)
            logger.info(f"[Telegram] 📸 Including analyzed image with LLM response: {analyzed_image_path}")
            self._telegram_draw_cursor_if_needed(screenshot_file)
        elif explicit_artifact_intent and not screenshot_file and screenshot_path_from_event and os.path.exists(screenshot_path_from_event):
            screenshot_file = Path(screenshot_path_from_event)
        elif explicit_artifact_intent and not screenshot_file:
            # Fallback: capture a screenshot only when the agent performed a visual action
            # but no screenshot was stored (e.g. mouse_movement + smart_open without screenshot_analyzer)
            _ACTION_INDICATORS = (
                'moved', 'clicked', 'opened', 'double-clicked', 'right-clicked',
                'scrolled', 'dragged', 'typed', 'navigated', 'switched',
                'launched', 'closed', 'minimized', 'maximized',
            )
            text_lower = (text or '').lower()
            if any(w in text_lower for w in _ACTION_INDICATORS):
                fallback = self._telegram_capture_screenshot()
                if fallback and fallback.exists():
                    screenshot_file = fallback
                    logger.info(f"[Telegram] 📸 Attached action-result screenshot: {screenshot_file}")
                else:
                    logger.debug(f"[Telegram] No screenshot for action response (fallback capture failed)")
            else:
                logger.debug(f"[Telegram] 📝 Text-only response (no visual action detected)")

        # Check if file already sent — skip TTS generation
        file_already_sent = self._telegram_check_file_already_sent_full(screenshot_path_from_event)
        if file_already_sent:
            logger.info("[Telegram] ⏭️ File already sent - skipping TTS audio generation")
            audio_file = None
        elif text and text.strip() and not wants_text_response and audio_file is None:
            # Generate TTS audio
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._start_typing_loop("record_voice")
            except Exception:
                pass
            audio_file = self._telegram_generate_tts(text)
        else:
            if not text or not text.strip():
                logger.warning(f"[Telegram] ⚠️ No text provided for TTS generation")

        # Fallback: if voice mode produced no audio, send text instead of nothing.
        if not wants_text_response and audio_file is None and text and text.strip():
            logger.info("[Telegram] 🔄 Voice mode but no audio generated — falling back to text response")
            text_to_send = text

        return text_to_send, audio_file, screenshot_file

    # ---- Helpers ----

    def _telegram_check_file_already_sent(self, screenshot_path_from_event):
        """Check if a file was already sent to Telegram (for Done messages)."""
        file_already_sent = (screenshot_path_from_event and os.path.exists(screenshot_path_from_event))
        if not file_already_sent:
            try:
                from PyQt6.QtWidgets import QApplication
                app = QApplication.instance()
                if app and hasattr(app, 'agent_session') and app.agent_session:
                    if hasattr(app.agent_session, 'llm_service') and app.agent_session.llm_service:
                        if hasattr(app.agent_session.llm_service, '_tts_service') and app.agent_session.llm_service._tts_service:
                            if hasattr(app.agent_session.llm_service._tts_service, '_telegram_file_sent'):
                                file_already_sent = app.agent_session.llm_service._tts_service._telegram_file_sent
            except Exception:
                pass
        return file_already_sent

    def _telegram_check_file_already_sent_full(self, screenshot_path_from_event):
        """Full check for file-already-sent (thread-local + TTS service + event path)."""
        file_from_tool = screenshot_path_from_event and os.path.exists(screenshot_path_from_event)
        thread_file_sent = hasattr(threading.current_thread(), 'telegram_file_sent') and threading.current_thread().telegram_file_sent
        tts_file_sent = False
        try:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app and hasattr(app, 'agent_session') and app.agent_session:
                if hasattr(app.agent_session, 'llm_service') and app.agent_session.llm_service:
                    if hasattr(app.agent_session.llm_service, '_tts_service') and app.agent_session.llm_service._tts_service:
                        tts_file_sent = getattr(app.agent_session.llm_service._tts_service, '_telegram_file_sent', False)
        except Exception:
            pass
        return file_from_tool or thread_file_sent or tts_file_sent

    def _telegram_capture_screenshot(self):
        """Capture a screenshot of the screen where the mouse is."""
        try:
            from distr.core.agent.tools.vision.screenshot_analyzer import get_current_mouse_screen, capture_screenshot
            import platform
            import subprocess

            temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
            temp_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            screenshot_file = temp_dir / f"telegram_screenshot_{timestamp}.png"

            screen = get_current_mouse_screen()
            if screen:
                try:
                    if platform.system() == "Darwin":
                        screen_geo = screen.geometry()
                        result = subprocess.run(
                            ['screencapture', '-x', '-R',
                             f"{screen_geo.left()},{screen_geo.top()},{screen_geo.width()},{screen_geo.height()}",
                             str(screenshot_file)],
                            capture_output=True, timeout=10,
                        )
                        if result.returncode == 0 and screenshot_file.exists():
                            logger.info(f"Captured screenshot: {screenshot_file} ({os.path.getsize(screenshot_file)} bytes)")
                            return screenshot_file
                        raise Exception("screencapture failed")
                    else:
                        pixmap = screen.grabWindow(0)
                        if pixmap and not pixmap.isNull() and pixmap.save(str(screenshot_file), 'PNG'):
                            logger.info(f"Captured screenshot: {screenshot_file} ({os.path.getsize(screenshot_file)} bytes)")
                            return screenshot_file
                        raise Exception("Failed to grab window")
                except Exception as e:
                    logger.warning(f"Failed to capture specific screen: {e}, falling back")
                    if capture_screenshot(str(screenshot_file), "full"):
                        return screenshot_file
            else:
                if capture_screenshot(str(screenshot_file), "full"):
                    return screenshot_file
        except Exception as e:
            logger.error(f"Failed to capture screenshot: {e}", exc_info=True)
        return None

    def _telegram_capture_screenshot_fallback(self):
        """Last-resort screenshot capture."""
        try:
            from distr.core.agent.tools.vision.screenshot_analyzer import capture_screenshot
            temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
            temp_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            screenshot_file = temp_dir / f"telegram_screenshot_fallback_{timestamp}.png"
            if capture_screenshot(str(screenshot_file), "current_mouse_screen"):
                logger.info(f"[Telegram] ✅ Fallback screenshot captured: {screenshot_file}")
                return screenshot_file
            logger.error("[Telegram] ❌ Fallback screenshot capture also failed")
        except Exception as e:
            logger.error(f"[Telegram] ❌ Fallback screenshot capture error: {e}", exc_info=True)
        return None

    def _telegram_draw_cursor_if_needed(self, screenshot_file):
        """Draw cursor marker on screenshot unless it's a generated image."""
        is_generated = False
        try:
            from distr.core.agent.tools.vision.image_generator import ImageGeneratorTool
            if ImageGeneratorTool._last_generated_image and str(screenshot_file) == ImageGeneratorTool._last_generated_image:
                is_generated = True
        except Exception:
            pass
        if not is_generated and "generated_image" in str(screenshot_file):
            is_generated = True
        if is_generated:
            logger.info(f"[Telegram] 🎨 Skipping cursor marker for generated image: {screenshot_file}")
            return
        try:
            self._telegram_draw_cursor_marker(str(screenshot_file))
        except Exception as e:
            logger.warning(f"Failed to draw cursor marker: {e}")

    def _telegram_draw_cursor_marker(self, image_path: str) -> str:
        """Draw cursor.png at the current cursor position on the screenshot."""
        try:
            import pyautogui
        except ImportError:
            return image_path
        try:
            from PIL import Image
            from distr.core.paths import IMAGES_DIR

            cursor_img_path = os.path.join(IMAGES_DIR, "cursor.png")
            if not os.path.exists(cursor_img_path):
                return image_path

            cursor_x, cursor_y = pyautogui.position()

            from distr.core.agent.tools.vision.screenshot_analyzer import get_current_mouse_screen
            screen = get_current_mouse_screen()

            img = Image.open(image_path)
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            img_width, img_height = img.size

            scale_factor = 1.0
            if screen:
                geo = screen.geometry()
                rel_x = cursor_x - geo.left()
                rel_y = cursor_y - geo.top()
                if img_width != geo.width() or img_height != geo.height():
                    sx = img_width / geo.width()
                    sy = img_height / geo.height()
                    scale_factor = (sx + sy) / 2.0
                    rel_x = int(rel_x * sx)
                    rel_y = int(rel_y * sy)
            else:
                rel_x, rel_y = cursor_x, cursor_y

            rel_x = max(0, min(rel_x, img_width - 1))
            rel_y = max(0, min(rel_y, img_height - 1))

            cursor_img = Image.open(cursor_img_path)
            if cursor_img.mode != 'RGBA':
                cursor_img = cursor_img.convert('RGBA')
            if scale_factor != 1.0:
                cursor_img = cursor_img.resize(
                    (int(cursor_img.width * scale_factor), int(cursor_img.height * scale_factor)),
                    Image.Resampling.LANCZOS,
                )

            img.paste(cursor_img, (rel_x, rel_y), cursor_img)

            if image_path.lower().endswith('.png'):
                img.save(image_path)
            else:
                rgb = Image.new('RGB', img.size, (255, 255, 255))
                rgb.paste(img, mask=img.split()[3] if img.mode == 'RGBA' else None)
                rgb.save(image_path)

            logger.info(f"[Telegram] 🎯 Drew cursor marker at ({rel_x}, {rel_y}) on {image_path}")
            return image_path
        except Exception as e:
            logger.warning(f"Failed to draw cursor marker: {e}")
            return image_path

    def _telegram_resolve_voice_settings(self, settings: dict):
        """Resolve TTS provider and voice model from the current chat, falling back to global settings."""
        from distr.core.agent.services.tts.outbound_voice import resolve_outbound_voice_settings

        provider_id, voice_id, provider_label = resolve_outbound_voice_settings(settings)
        return provider_label, voice_id

    def _telegram_generate_tts(self, text: str):
        """Generate TTS audio file for Telegram voice note."""
        try:
            from distr.core.agent.constants import normalize_voice_provider
            from distr.core.agent.services.tts.registry import tts_registry

            settings = load_settings_from_db()
            tts_provider, voice_id = self._telegram_resolve_voice_settings(settings)
            temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
            temp_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

            provider_id = normalize_voice_provider(tts_provider)
            # espeak/phonemizer can raise a line-count mismatch for multi-line
            # notification text even though spoken audio has no line semantics.
            # Normalising whitespace also keeps remote workflow updates compact.
            spoken_text = re.sub(r"\s+", " ", str(text or "")).strip()
            if not spoken_text:
                return None

            try:
                descriptor = tts_registry.get(provider_id)
            except KeyError:
                logger.warning(f"Unknown TTS provider: {tts_provider}")
                return None

            audio_file = temp_dir / f"telegram_tts_{timestamp}.wav"
            try:
                descriptor.generate_audio(spoken_text, voice_id or descriptor.default_voice, 1.0, str(audio_file))
                logger.info(f"Generated {provider_id} TTS audio: {audio_file} ({os.path.getsize(audio_file)} bytes), voice={voice_id}")
                return audio_file
            except ImportError:
                logger.warning(f"{provider_id} TTS library not available")
            except ValueError as e:
                logger.warning("%s TTS unavailable for Telegram voice note: %s", provider_id, e)
            except Exception as e:
                logger.error(f"Failed to generate {provider_id} TTS audio: {e}", exc_info=True)

        except Exception as e:
            logger.error(f"Failed to generate TTS audio: {e}", exc_info=True)
        return None

    @staticmethod
    def _convert_wav_to_ogg(wav_path):
        """Convert a WAV file to OGG Opus for Telegram voice notes.

        Returns the Path to the OGG file, or the original WAV path on failure.
        """
        from pathlib import Path
        ogg_path = Path(str(wav_path).rsplit('.', 1)[0] + '.ogg')
        try:
            import subprocess
            result = subprocess.run(
                ['ffmpeg', '-y', '-i', str(wav_path), '-c:a', 'libopus', '-b:a', '64k', str(ogg_path)],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0 and ogg_path.exists():
                wav_size = wav_path.stat().st_size
                ogg_size = ogg_path.stat().st_size
                logger.info(f"[Telegram] Converted WAV→OGG Opus: {wav_size:,} → {ogg_size:,} bytes ({ogg_size * 100 // wav_size}%)")
                return ogg_path
            logger.warning(f"[Telegram] ffmpeg WAV→OGG failed: {result.stderr[:200]}")
        except FileNotFoundError:
            logger.debug("[Telegram] ffmpeg not found — sending WAV as-is")
        except Exception as e:
            logger.warning(f"[Telegram] WAV→OGG conversion failed: {e}")
        return wav_path

    def _telegram_cleanup_temp_files(self, audio_file, screenshot_file, analyzed_image_path):
        """Clean up temporary files after sending to Telegram."""
        try:
            if audio_file and audio_file.exists():
                audio_file.unlink()
            if screenshot_file and screenshot_file.exists():
                if "decisions_ai_telegram" in str(screenshot_file) or "temp" in str(screenshot_file).lower():
                    screenshot_file.unlink()
            if analyzed_image_path and os.path.exists(analyzed_image_path):
                if "decisions_ai_telegram" in str(analyzed_image_path) or "decisions_ai_telegram_analyzed" in str(analyzed_image_path):
                    os.unlink(analyzed_image_path)
        except Exception as e:
            logger.warning(f"Failed to clean up temp files: {e}")

    # ------------------------------------------------------------------
    # send_file_to_telegram
    # ------------------------------------------------------------------

    def _evt_send_file_to_telegram(self, data):
        file_path = data.get('file_path')
        file_name = data.get('file_name', '')
        file_type = data.get('file_type', 'document')

        logger.info(f"[EVENT QUEUE] Received send_file_to_telegram event: file_path={file_path}, file_type={file_type}")

        has_tm = hasattr(self, 'telegram_manager')
        connected = has_tm and self.telegram_manager.is_connected() if has_tm else False

        explicit_artifact_intent = bool(
            data.get('explicit_artifact_intent')
            or data.get('explicit_user_request')
            or data.get('allow_artifacts')
        )

        if has_tm and file_path:
            try:
                if not os.path.exists(file_path) or os.path.getsize(file_path) <= 0:
                    logger.warning("[EVENT QUEUE] Skipping empty or missing Telegram file: %s", file_path)
                    return
            except OSError:
                logger.warning("[EVENT QUEUE] Skipping unreadable Telegram file: %s", file_path)
                return
            if not explicit_artifact_intent:
                logger.info("[EVENT QUEUE] Skipping unsolicited Telegram file: %s", file_path)
                return
            if not connected:
                logger.warning("[EVENT QUEUE] Telegram not connected; queuing outbound file for reconnect")
            type_text = {
                'image': 'image',
                'audio': 'audio file',
                'video': 'video',
                'document': 'document',
            }.get(file_type, 'file')
            caption = f"Sending {type_text}: {file_name}"
            decision = HumanEngagementService(
                telegram_manager=self.telegram_manager,
                allow_telegram=True,
            ).decide(EngagementIntent(
                source="app_event",
                surface="telegram",
                kind="artifact_delivery",
                priority="normal",
                subject_type="file",
                subject_id=str(file_path),
                state_fingerprint=str(os.path.getmtime(file_path)),
                body=caption,
                attachments=[EngagementAttachment(path=file_path, kind=file_type, name=file_name)],
                explicit_artifact_intent=True,
            ))
            if not decision.should_send:
                logger.info("[EVENT QUEUE] Engagement policy suppressed Telegram file: %s", decision.suppress_reason)
                return
            caption = decision.final_text or caption

            if file_type == 'image':
                self.telegram_manager.send_to_telegram(text=caption, screenshot_path=file_path)
            elif file_type == 'audio':
                self.telegram_manager.send_to_telegram(text=caption, audio_file_path=file_path)
            elif file_type == 'video':
                self.telegram_manager.send_to_telegram(text=caption, video_path=file_path)
            else:
                self.telegram_manager.send_to_telegram(text=caption, document_path=file_path)
            logger.info(f"[EVENT QUEUE] ✅ Sent {file_type} to Telegram: {file_name}")
        else:
            logger.warning(f"[EVENT QUEUE] ⚠️ Cannot send file - has_manager={has_tm}, connected={connected}, file_path={file_path}")

    # ------------------------------------------------------------------
    # Mouse screen info
    # ------------------------------------------------------------------

    def _evt_get_mouse_screen(self):
        logger.info("[EVENT QUEUE] Received get_current_mouse_screen request from agent")
        screen_info = self.get_current_mouse_screen_info()
        if screen_info:
            try:
                self.agent_event_queue.put(('current_mouse_screen_response', screen_info), block=False)
            except Exception as e:
                logger.error(f"[EVENT QUEUE] Failed to send screen info response: {e}")
        else:
            logger.warning("[EVENT QUEUE] Could not get current mouse screen info")

    # ------------------------------------------------------------------
    # File operation confirmation
    # ------------------------------------------------------------------

    def _evt_file_operation_confirmation(self, data):
        confirmation_id = data.get('confirmation_id')
        plan = data.get('plan')
        operation_type = data.get('operation_type', 'UNKNOWN')
        source_path = data.get('source_path', '')

        logger.info(f"[EVENT QUEUE] File operation confirmation: {operation_type} on {source_path} (ID: {confirmation_id})")

        if not (plan and confirmation_id):
            logger.warning("[EVENT QUEUE] Invalid file operation confirmation request: missing plan or confirmation_id")
            return

        agent_command_queue_ref = getattr(self, 'agent_command_queue', None)
        confirmation_results_dict_ref = getattr(self, 'confirmation_results_dict', None)

        def show_confirmation_dialog():
            confirmed = False
            command_queue_sent = False
            try:
                from distr.gui.dialogs.file_operation import confirm_file_operations_with_plan
                try:
                    confirmed = confirm_file_operations_with_plan(
                        plan,
                        require_confirmation_phrase=True,
                        confirmation_phrase="confirm file changes",
                        parent_window=getattr(self, 'oracle_window', None),
                    )
                    logger.info(f"[EVENT QUEUE] ✅ File operation confirmation result: {confirmed} (ID: {confirmation_id})")
                except (KeyboardInterrupt, SystemExit):
                    confirmed = False
                    raise
                except Exception as e:
                    logger.error(f"[EVENT QUEUE] ❌ Error in confirmation dialog: {e}", exc_info=True)
                    confirmed = False
            except Exception as e:
                logger.error(f"[EVENT QUEUE] ❌ Error importing confirmation dialog: {e}", exc_info=True)
                confirmed = False

            # Send via command queue (primary)
            for attempt in range(3):
                try:
                    if agent_command_queue_ref:
                        agent_command_queue_ref.put(('file_operation_confirmation_response', {
                            'confirmation_id': confirmation_id, 'confirmed': confirmed,
                        }), block=False)
                        command_queue_sent = True
                        logger.info(f"[EVENT QUEUE] ✅ Sent confirmation via command_queue: confirmed={confirmed} (ID: {confirmation_id})")
                        break
                except Exception as e:
                    if attempt == 2:
                        logger.error(f"[EVENT QUEUE] ❌ Failed to send confirmation after 3 attempts: {e}")
                    else:
                        time.sleep(0.1)

            # Also store in shared dict (secondary)
            try:
                if confirmation_results_dict_ref is not None:
                    confirmation_results_dict_ref[confirmation_id] = {
                        'confirmed': confirmed, 'dont_show_again': False,
                    }
            except (BrokenPipeError, OSError, ConnectionError) as e:
                logger.warning(f"[EVENT QUEUE] Manager connection broken: {e}")
            except Exception as e:
                logger.warning(f"[EVENT QUEUE] Failed to store in confirmation_results_dict: {e}")

            if not command_queue_sent:
                logger.error("[EVENT QUEUE] CRITICAL: Failed to send confirmation via both mechanisms!")

        def safe_show():
            try:
                show_confirmation_dialog()
            except (SystemExit, KeyboardInterrupt):
                raise
            except BaseException as e:
                logger.critical(f"[EVENT QUEUE] OUTER SAFETY: {e}", exc_info=True)
                try:
                    if agent_command_queue_ref:
                        agent_command_queue_ref.put(('file_operation_confirmation_response', {
                            'confirmation_id': confirmation_id, 'confirmed': False,
                        }), block=False)
                except Exception:
                    pass

        try:
            QTimer.singleShot(10, safe_show)
        except Exception as e:
            logger.critical(f"[EVENT QUEUE] ❌ Failed to schedule dialog: {e}", exc_info=True)
            try:
                if agent_command_queue_ref:
                    agent_command_queue_ref.put(('file_operation_confirmation_response', {
                        'confirmation_id': confirmation_id, 'confirmed': False,
                    }), block=False)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Rename preview
    # ------------------------------------------------------------------

    def _evt_rename_preview(self, data):
        renames = data.get('renames', [])
        confirmation_id = data.get('confirmation_id')

        if not (renames and confirmation_id):
            logger.warning("[EVENT QUEUE] Invalid rename preview request: missing renames or confirmation_id")
            return

        agent_command_queue_ref = getattr(self, 'agent_command_queue', None)
        confirmation_results_dict_ref = getattr(self, 'confirmation_results_dict', None)

        def show_rename_preview_dialog():
            confirmed = False
            try:
                from distr.gui.dialogs.rename_preview import show_rename_preview
                confirmed = show_rename_preview(
                    renames,
                    parent=getattr(self, 'oracle_window', None),
                    title=f"Preview {len(renames)} Rename(s)",
                )
                logger.info(f"[EVENT QUEUE] Rename preview result: {confirmed}")
            except Exception as e:
                logger.error(f"[EVENT QUEUE] Error showing rename preview dialog: {e}", exc_info=True)

            try:
                if agent_command_queue_ref:
                    agent_command_queue_ref.put(('rename_preview_response', {
                        'confirmation_id': confirmation_id, 'confirmed': confirmed,
                    }), block=False)
            except Exception as e:
                logger.error(f"[EVENT QUEUE] Failed to send rename preview result: {e}")

            try:
                if confirmation_results_dict_ref is not None:
                    confirmation_results_dict_ref[confirmation_id] = {'confirmed': confirmed}
            except Exception as e:
                logger.warning(f"[EVENT QUEUE] Failed to store in confirmation_results_dict: {e}")

        QTimer.singleShot(10, show_rename_preview_dialog)

    # ------------------------------------------------------------------
    # Quota exceeded fallback
    # ------------------------------------------------------------------

    def _handle_quota_exceeded_fallback(self):
        """Handle ElevenLabs quota exceeded by switching to Kokoro and speaking error message."""
        logger.info("[QUOTA FALLBACK] Starting automatic fallback to Kokoro")
        try:
            current_settings = load_settings_from_db()
            current_settings['tts_provider'] = 'Kokoro (Offline)'
            save_settings_to_db(current_settings)
            self.settings = current_settings
            self._send_command_to_agent('hot_swap_tts', {
                'voice_provider': 'Kokoro (Offline)',
                'voice_model': current_settings.get('kokoro_voice', ''),
            })
            error_message = "You've exceeded your quota on ElevenLabs. I've automatically switched to Kokoro."
            QTimer.singleShot(500, lambda: self._speak_quota_error_message(error_message))
        except Exception as e:
            logger.error(f"[QUOTA FALLBACK] Error during fallback: {e}", exc_info=True)

    def _speak_quota_error_message(self, message: str):
        """Speak the quota error message using the current TTS provider."""
        try:
            self._send_command_to_agent('speak_text_directly', {'text': message})
        except Exception as e:
            logger.error(f"[QUOTA FALLBACK] Error speaking message: {e}", exc_info=True)
    def _evt_generic_confirmation(self, data):
        confirmation_id = data.get("confirmation_id")
        if not confirmation_id:
            logger.warning("[EVENT QUEUE] Generic confirmation missing confirmation_id")
            return
        title = data.get("title") or "Confirm action"
        message = data.get("message") or "Allow this action?"
        result_store = getattr(self, "confirmation_results_dict", None)

        def show_confirmation():
            answer = QtWidgets.QMessageBox.question(
                getattr(self, "oracle_window", None),
                title,
                message,
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No,
            )
            approved = answer == QtWidgets.QMessageBox.StandardButton.Yes
            if result_store is not None:
                result_store[confirmation_id] = {"approved": approved}
            logger.info(
                "[EVENT QUEUE] Generic confirmation result approved=%s id=%s",
                approved,
                confirmation_id,
            )

        QTimer.singleShot(0, show_confirmation)
