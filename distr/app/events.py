"""Agent event-queue dispatcher mixin for the Application class.

Handles all events coming from the agent subprocess via ``agent_event_queue``.
The giant ``check_agent_events`` method is split into per-domain helpers so each
handler stays readable.
"""

import logging
import time

from PySide6 import QtCore, QtWidgets
from PySide6.QtCore import QTimer as QTimer  # Public hook used by the audio event timer proxy.

from distr.core.signals import signal_manager
from distr.core.runtime_lifecycle import append_runtime_event
from distr.core.dock_app import check_dock_activation_request

logger = logging.getLogger(__name__)


from distr.app.events_chat_audio_mixin import EventsChatAudioMixin
from distr.app.events_telegram_mixin import EventsTelegramMixin
from distr.app.events_confirmations_mixin import EventsConfirmationsMixin


class EventHandlerMixin(
    EventsChatAudioMixin,
    EventsTelegramMixin,
    EventsConfirmationsMixin,
):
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
                elif event in ("tts_level", "tts_phones"):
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
        from distr.core.turn_runtime.arbiter import arbiter_for
        gate = gate_for(self)
        arbiter = arbiter_for(self)
        if event in {
            "stt_capture_started", "stt_capture_stopped", "dictation_started", "dictation_stopped",
            "dictation_processing_started", "dictation_processing_finished", "remote_turn_signal",
            "tts_started", "playback_finished", "tts_stopped", "tts_error", "read_aloud_finished",
        }:
            arbiter.on_speech_event(event, data)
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
            from distr.core.turn_runtime.arbiter import submit_speech as submit_arbiter_speech
            if gate.active or gate.busy() or gate.last_signal > data.get("_turn_gate_signal_at", float("-inf")):
                submit_background(self, data)
            else:
                def _deliver_background(payload, original=data):
                    deliver_focused(self, {
                        **original,
                        "text": payload.get("text") or original.get("text", ""),
                        "turn_id": payload.get("turn_id"),
                        "_turn_gate_released": True,
                        "_arbiter_delivered": True,
                    })

                submit_arbiter_speech(self, data, deliver=_deliver_background)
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
        elif event == 'tts_phones':
            oracle = getattr(self, 'oracle_window', None)
            if (getattr(self, '_tts_active_sessions', 0) > 0
                    and data.get('playback_id') == self._tts_current_playback_id):
                lip = getattr(oracle, '_lip_sync', None)
                if lip:
                    scope = {'skin': data['skin']} if data.get('skin') else {}
                    lip.schedule_phones(data['play_at'], data['phones'], **scope)
                char3d = getattr(oracle, '_character_3d_widget', None)
                if char3d is not None and getattr(getattr(oracle, '_skin_config', None), 'type', None) == '3d':
                    if not data.get('skin') or data['skin'] == oracle._skin_folder:
                        char3d.schedule_phones(data['play_at'], data['phones'])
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
                        'stop_action_recording', 'play_action_by_id', 'play_action_by_name',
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
            from distr.core.telegram_run_record import run_record_for, work_digest_for
            manager = getattr(self, "telegram_manager", None)
            if manager is not None:
                if data.get("kind") == "success" and not data.get("stop_receipt"):
                    work_digest_for(manager).enqueue(
                        key=str(data.get("key") or ""),
                        text=str(data.get("text") or ""),
                        kind="success",
                        title=str(data.get("title") or ""),
                    )
                else:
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
        elif event == 'base_jump_act_rpc':
            self._evt_base_jump_act_rpc(data)

    def _ensure_base_jump_actuator_rpc_host(self):
        """Lazily create the GUI-process BaseJumpActuator RPC host without touching any mic or Live socket."""
        host = getattr(self, "_base_jump_actuator_rpc_host", None)
        if host is None:
            from distr.core.agent.services.live.actuator_ipc import GuiActuatorRpcHost

            host = GuiActuatorRpcHost(parent=self if isinstance(self, QtCore.QObject) else None)
            try:
                host.start_unix_server()
            except Exception as exc:
                logger.debug("GuiActuatorRpcHost unix socket bind skipped: %s", exc)
            self._base_jump_actuator_rpc_host = host
        return host

    def _evt_base_jump_act_rpc(self, data):
        """Dispatch structured base_jump_act RPC to worker thread without blocking the Qt main loop."""
        host = self._ensure_base_jump_actuator_rpc_host()
        host.handle_rpc_event(data if isinstance(data, dict) else {}, getattr(self, "confirmation_results_dict", None))

