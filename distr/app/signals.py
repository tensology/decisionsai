"""Signal bridging mixin — connects Qt signals to the agent subprocess command queue."""

import logging
import json
import re
import threading
import time
from queue import Full, Queue

from PySide6.QtCore import QTimer

from distr.core.settings import load_settings_from_db, save_settings_to_db
from distr.core.signals import signal_manager
from distr.core.util.speak_flag import coerce_speak_enabled
from distr.core.human_engagement import EngagementIntent, HumanEngagementService

logger = logging.getLogger(__name__)


class SignalBridgeMixin:
    def _interrupt_tts_for_hotkey(self, reason: str) -> bool:
        """Stop a playing reply the moment a voice hotkey is pressed.

        The agent's own barge-in needs microphone audio first, which lags a
        hotkey press by hundreds of milliseconds. This reuses the stop button's
        path instead: hide the player immediately, then tell the agent to flush
        the output buffer.

        Returns True when an interruption was requested.
        """
        playing = False
        try:
            player = getattr(self, 'player_window', None)
            playing = bool(
                getattr(self, '_tts_active_sessions', 0) > 0
                or (player is not None and player.isVisible())
                or (hasattr(self, '_player_is_on_screen') and self._player_is_on_screen())
            )
        except Exception:
            playing = getattr(self, '_tts_active_sessions', 0) > 0
        if not playing:
            return False
        logger.info("[HOTKEY] Interrupting TTS (%s)", reason)
        try:
            signal_manager.interrupt_tts.emit()
        except Exception as exc:
            logger.debug("interrupt_tts emit failed: %s", exc)
            return False
        return True

    """Bridges Qt signals from the GUI to the agent subprocess via command queue."""

    def _chat_id_exists(self, chat_id) -> bool:
        try:
            chat_id_int = int(chat_id)
        except (TypeError, ValueError):
            return False
        try:
            from distr.core.db import Chat, get_session
            from distr.core.workflow.development_threads import resolve_conversational_chat_id

            with get_session() as session:
                return resolve_conversational_chat_id(session, chat_id_int) is not None
        except Exception:
            return True

    def _route_explicit_work_intake(
        self,
        chat_id,
        message,
        *,
        source: str = "web",
        intake_context=None,
    ) -> bool:
        """Route explicit cmds and work-intent through WorkIntake; casual chat continues."""
        # The agent decides work vs conversation now (see WORK ROUTING in the
        # system prompt). Pre-routing typed text through WorkIntake with English
        # phrase heuristics was brittle — it swallowed remarks that merely
        # mentioned work words, and missed requests phrased differently. Hand the
        # text to the agent and let it call the ticket/development tools itself.
        return False
        clean = str(message or "").strip()
        if not clean:
            return False
        # Explicit recorded-action playback is a local command, not project
        # work. Let the agent's deterministic fast-action path execute it
        # before WorkIntake can turn "run action X" into a ticket/workflow.
        try:
            from distr.core.agent.services.llm.fast_action_detector import is_direct_action_playback

            if is_direct_action_playback(clean):
                return False
        except Exception:
            logger.debug("Direct action playback preflight failed", exc_info=True)
        try:
            from distr.core.work_intake import WorkIntake, get_work_intake_service

            context = intake_context if isinstance(intake_context, dict) else {}
            supplied_metadata = context.get("metadata")
            metadata = {
                "chat_id": int(chat_id) if str(chat_id or "").isdigit() else None,
            }
            if isinstance(supplied_metadata, dict):
                metadata.update(supplied_metadata)

            project_hint = str(
                context.get("project_hint")
                or metadata.get("project_id")
                or metadata.get("active_project_id")
                or metadata.get("project_name")
                or ""
            ).strip()
            # Prefer the Chat thread's linked project so typed/oracle work lands
            # on the correct board without requiring an explicit project name.
            if not project_hint and str(chat_id or "").isdigit():
                try:
                    from distr.core.db import Chat, get_session
                    from distr.core.workflow.development_threads import resolve_conversational_chat_id

                    with get_session() as session:
                        resolved = resolve_conversational_chat_id(session, int(chat_id))
                        chat = session.get(Chat, int(resolved or chat_id))
                        if chat is not None and getattr(chat, "project_id", None):
                            project_hint = str(int(chat.project_id))
                            metadata.setdefault("active_project_id", int(chat.project_id))
                except Exception:
                    logger.debug("Work intake project lookup failed", exc_info=True)

            intake = WorkIntake(
                source=source,
                user_text=clean,
                source_thread_id=str(chat_id or ""),
                source_message_id=str(context.get("source_message_id") or ""),
                requested_outcome=str(context.get("requested_outcome") or ""),
                project_hint=project_hint,
                metadata=metadata,
            )
            # The generated UID is authoritative. Carry it through the agent
            # request so a final answer can bind to this exact intake even when
            # multiple conversational requests overlap in the same chat.
            context["intake_uid"] = intake.intake_uid
            decision = get_work_intake_service().ingest(intake)
            if not decision.handled:
                return False
            manager = getattr(self, "chat_manager", None)
            if manager is not None and chat_id:
                manager.add_assistant_message(int(chat_id), decision.response_text or "Your request was routed.")
            logger.info(
                "Desktop request routed chat_id=%s action=%s ticket=%s run=%s",
                chat_id, decision.action.value, decision.ticket_id, decision.workflow_run_id,
            )
            return True
        except Exception:
            logger.exception("Desktop request routing failed; falling back to conversational agent")
            return False

    def _resolve_workflow_report_chat_id(self):
        """Return the active agent chat id for workflow reports, if known."""
        cm = getattr(self, "chat_manager", None)
        if cm is not None:
            try:
                chat_id = cm.get_current_chat()
                if chat_id and self._chat_id_exists(chat_id):
                    return int(chat_id)
            except Exception:
                pass
        try:
            settings = load_settings_from_db()
            for key in ("agent_current_chat_id", "last_chat_id"):
                chat_id = settings.get(key)
                if chat_id and self._chat_id_exists(chat_id):
                    return int(chat_id)
        except Exception:
            pass
        return None

    def _persist_workflow_system_activity(self, report_text: str) -> None:
        """Record workflow completion on the chat timeline — not as a fake user prompt."""
        clean = (report_text or "").strip()
        if not clean:
            return
        lower = clean.lower()
        if "didn't work out" in lower or " didn't clear" in lower:
            status = "failed"
        elif "stopped that run" in lower or "cancel" in lower:
            status = "cancelled"
        else:
            status = "completed"

        meta = self._workflow_report_run_metadata(clean)
        run_id = meta.get("run_id")
        try:
            if run_id:
                from distr.core.workflow.chat_trace import record_workflow_chat_event

                record_workflow_chat_event(
                    int(run_id),
                    "run_completed",
                    status=status,
                    summary=clean,
                    phase="completion",
                )
                return
            chat_id = self._resolve_workflow_report_chat_id()
            if chat_id:
                from distr.core.workflow.chat_trace import record_chat_workflow_event

                record_chat_workflow_event(
                    int(chat_id),
                    "run_completed",
                    status=status,
                    summary=clean,
                    phase="completion",
                )
        except Exception:
            logger.debug("Workflow system activity persist failed", exc_info=True)

    def _deliver_workflow_finished_report(self, session_id: int, summary: str) -> None:
        """Drain the workflow report queue and surface completion as system activity."""
        from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge

        report_text = (summary or "").strip()
        try:
            reports = WorkflowAgentBridge.get_pending_reports(session_id)
            if reports:
                report_text = str(reports[-1].get("report") or report_text).strip()
        except Exception:
            logger.debug(
                "Workflow finished: could not drain report queue for session %d",
                session_id,
                exc_info=True,
            )
        if not report_text:
            logger.warning(
                "Workflow finished: no report text for session %d, skipping delivery",
                session_id,
            )
            return
        if self._workflow_report_is_automation(report_text):
            logger.info(
                "Workflow finished: automation report for session %d stays in automation/chat ledger",
                session_id,
            )
            return

        self._persist_workflow_system_activity(report_text)
        self._send_workflow_report_to_telegram(session_id, report_text)
        logger.info(
            "Workflow finished: recorded system activity for session %d (no chat agent prompt)",
            session_id,
        )

    def _workflow_report_run_metadata(self, report_text):
        """Return AutoWorkflowRun metadata referenced by a workflow report, when available."""
        match = re.search(r"\brun\s+(\d+)\b", str(report_text or ""), flags=re.IGNORECASE)
        if not match:
            return {}
        try:
            run_id = int(match.group(1))
        except (TypeError, ValueError):
            return {}
        try:
            from distr.core.db import get_session
            from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun

            with get_session() as session:
                row = (
                    session.query(AutoWorkflowRun, AutoWorkflow)
                    .outerjoin(AutoWorkflow, AutoWorkflow.id == AutoWorkflowRun.workflow_id)
                    .filter(AutoWorkflowRun.id == run_id)
                    .first()
                )
                if not row:
                    return {"run_id": run_id}
                run, workflow = row
                try:
                    run_data = json.loads(run.run_data or "{}")
                    if not isinstance(run_data, dict):
                        run_data = {}
                except Exception:
                    run_data = {}
                marker = {}
                if workflow is not None:
                    try:
                        marker = json.loads(workflow.context_rules or "{}")
                        if not isinstance(marker, dict):
                            marker = {}
                    except Exception:
                        marker = {}
                return {
                    "run_id": run_id,
                    "workflow_id": getattr(run, "workflow_id", None),
                    "workflow_type": getattr(workflow, "workflow_type", "") if workflow is not None else "",
                    "workflow_marker": marker,
                    "run_data": run_data,
                }
        except Exception:
            logger.debug("Workflow report metadata lookup failed", exc_info=True)
            return {}

    def _workflow_report_is_automation(self, report_text) -> bool:
        meta = self._workflow_report_run_metadata(report_text)
        run_data = meta.get("run_data") if isinstance(meta, dict) else {}
        marker = meta.get("workflow_marker") if isinstance(meta, dict) else {}
        if not isinstance(run_data, dict):
            run_data = {}
        if not isinstance(marker, dict):
            marker = {}
        return (
            str(run_data.get("source_type") or "").strip().lower() == "automation"
            or str(run_data.get("phase") or "").strip().lower() == "scheduled_automation"
            or str(run_data.get("execution_mode") or "").strip().lower() == "agent_chat_orchestrator"
            or str(marker.get("decisions_surface") or "").strip().lower() == "automation"
        )

    def _bridge_signals_to_agent(self):
        """Bridge PyQt signals to agent process command queue"""
        # Disconnect existing connections to avoid duplicates
        try:
            signal_manager.push_to_talk_start.disconnect()
            signal_manager.push_to_talk_stop.disconnect()
            signal_manager.dictation_hotkey_pressed.disconnect()
            signal_manager.dictation_hotkey_released.disconnect()
            signal_manager.ticket_dictation_hotkey_pressed.disconnect()
            signal_manager.ticket_dictation_hotkey_released.disconnect()
            signal_manager.voice_set_is_listening.disconnect()
            signal_manager.hands_free_command_requested.disconnect()
            signal_manager.playback_speed_changed.disconnect()
        except (TypeError, RuntimeError):
            pass  # Signals weren't connected, that's fine
        
        # Push-to-talk signals. A hotkey press must silence the voice instantly and
        # quick-pause Basejump Live (if active) so the user can speak to the agent or dictate.
        def _pause_live_for_hotkey(reason: str) -> None:
            oracle = getattr(self, "oracle_window", None)
            if oracle is not None and hasattr(oracle, "pause_live_desktop_for_hotkey"):
                try:
                    oracle.pause_live_desktop_for_hotkey(reason)
                except Exception as exc:
                    logger.debug("pause_live_desktop_for_hotkey failed (%s): %s", reason, exc)

        def _resume_live_after_hotkey(delay_ms: int) -> None:
            oracle = getattr(self, "oracle_window", None)
            if oracle is not None and hasattr(oracle, "resume_live_desktop_after_hotkey"):
                try:
                    oracle.resume_live_desktop_after_hotkey(delay_ms=delay_ms)
                except Exception as exc:
                    logger.debug("resume_live_desktop_after_hotkey failed: %s", exc)

        def on_push_to_talk_start():
            _pause_live_for_hotkey("push_to_talk_start")
            self._interrupt_tts_for_hotkey("push_to_talk_start")
            self._send_command_to_agent('push_to_talk_start', {})

        def on_push_to_talk_stop():
            self._send_command_to_agent('push_to_talk_stop', {})
            _resume_live_after_hotkey(delay_ms=1600)

        signal_manager.push_to_talk_start.connect(on_push_to_talk_start)
        signal_manager.push_to_talk_stop.connect(on_push_to_talk_stop)

        # Hold-to-dictate hotkey — same STT capture path as PTT (agent subprocess cannot receive Qt emits from GUI)
        def on_dictation_hotkey_pressed():
            _pause_live_for_hotkey("dictation_hotkey_pressed")
            self._interrupt_tts_for_hotkey("dictation_hotkey_pressed")
            self._send_command_to_agent('dictation_hotkey_pressed', {})

        def on_dictation_hotkey_released():
            self._send_command_to_agent('dictation_hotkey_released', {})
            _resume_live_after_hotkey(delay_ms=2400)

        signal_manager.dictation_hotkey_pressed.connect(on_dictation_hotkey_pressed)
        signal_manager.dictation_hotkey_released.connect(on_dictation_hotkey_released)

        def on_ticket_dictation_hotkey_pressed():
            _pause_live_for_hotkey("ticket_dictation_hotkey_pressed")
            self._interrupt_tts_for_hotkey("ticket_dictation_hotkey_pressed")
            self._send_command_to_agent('ticket_dictation_hotkey_pressed', {})

        def on_ticket_dictation_hotkey_released():
            self._send_command_to_agent('ticket_dictation_hotkey_released', {})
            _resume_live_after_hotkey(delay_ms=2400)

        signal_manager.ticket_dictation_hotkey_pressed.connect(on_ticket_dictation_hotkey_pressed)
        signal_manager.ticket_dictation_hotkey_released.connect(on_ticket_dictation_hotkey_released)
        logger.info("Connected dictation and ticket dictation hotkeys to agent command queue")



        # Interrupt TTS signal - when agent is dead, hide player locally (command won't reach agent)
        signal_manager.interrupt_tts.connect(self._on_interrupt_tts)
        signal_manager.chat_cancel_requested.connect(
            lambda chat_id, turn_id: self._send_command_to_agent(
                'cancel_chat_turn', {'chat_id': chat_id, 'turn_id': turn_id}
            )
        )
        
        # Listening state signals
        signal_manager.voice_set_is_listening.connect(
            lambda enabled: self._send_command_to_agent('set_listening', {'enabled': enabled})
        )
        
        # Hands-free commands are distinct from agent-to-GUI state updates. Keeping
        # these paths separate prevents a reported state change from echoing back
        # to the agent and lets an explicit disable carry its restore policy once.
        signal_manager.hands_free_command_requested.connect(
            lambda enabled, clear_pending_restore: self._send_command_to_agent(
                'set_hands_free',
                {
                    'enabled': enabled,
                    'clear_pending_restore': clear_pending_restore,
                },
            )
        )
        
        # Playback speed signals
        def on_playback_speed_changed(speed):
            logger.info(f"Received playback_speed_changed signal: {speed:.1f}x")
            self.current_playback_speed = speed
            self._send_command_to_agent('set_playback_speed', {'speed': speed})
        self._playback_speed_handler = on_playback_speed_changed
        signal_manager.playback_speed_changed.connect(on_playback_speed_changed)
        logger.info("Connected playback_speed_changed signal to agent command queue")
        
        # Speech volume signals
        def on_speech_volume_changed(volume):
            logger.info(f"Received speech_volume_changed signal: {volume}%")
            self._send_command_to_agent('set_speech_volume', {'volume': volume})
        self._speech_volume_handler = on_speech_volume_changed
        signal_manager.speech_volume_changed.connect(on_speech_volume_changed)
        logger.info("Connected speech_volume_changed signal to agent command queue")
        
        # VAD threshold signals
        def on_vad_threshold_changed(threshold):
            logger.info(f"Received vad_threshold_changed signal: {threshold}")
            self._send_command_to_agent('set_vad_threshold', {'threshold': threshold})
        self._vad_threshold_handler = on_vad_threshold_changed
        signal_manager.vad_threshold_changed.connect(on_vad_threshold_changed)
        logger.info("Connected vad_threshold_changed signal to agent command queue")

        # Barge-in policy (smart / always / off)
        def on_bargein_mode_changed(mode):
            logger.info(f"Received bargein_mode_changed signal: {mode}")
            self._send_command_to_agent('set_bargein_mode', {'mode': mode})
        self._bargein_mode_handler = on_bargein_mode_changed
        signal_manager.bargein_mode_changed.connect(on_bargein_mode_changed)
        logger.info("Connected bargein_mode_changed signal to agent command queue")
        
        # ElevenLabs voice_settings (only when provider is ElevenLabs)
        def on_elevenlabs_voice_settings_changed(stability, similarity_boost, style, use_speaker_boost):
            self._send_command_to_agent('set_elevenlabs_voice_settings', {
                'stability': stability, 'similarity_boost': similarity_boost,
                'style': style, 'use_speaker_boost': use_speaker_boost
            })
        signal_manager.elevenlabs_voice_settings_changed.connect(on_elevenlabs_voice_settings_changed)
        logger.info("Connected elevenlabs_voice_settings_changed signal to agent command queue")
        
        # Chat input signals (4th arg speak: when not None, agent sets speaker before processing - used by web)
        def on_send_text_input(text, is_telegram=False, uploaded_image_path=None, speak=None):
            try:
                from distr.core.notification_routing import record_surface_activity

                surface = None
                if isinstance(speak, dict):
                    surface = speak.get("surface")
                record_surface_activity(str(surface or ("telegram" if is_telegram else "desktop")))
            except Exception:
                pass
            params = {'text': text, 'is_telegram': is_telegram, 'uploaded_image_path': uploaded_image_path}
            if isinstance(speak, dict):
                if speak.get('speak') is not None:
                    params['speak'] = bool(speak.get('speak'))
                if speak.get('input_type'):
                    params['telegram_input_type'] = str(speak.get('input_type'))
                if speak.get('surface'):
                    params['external_surface'] = str(speak.get('surface'))
                telegram_source = speak.get("telegram_source")
                if is_telegram and speak.get("surface") == "telegram" and isinstance(telegram_source, dict):
                    params["telegram_source"] = telegram_source
                if speak.get('request_id'):
                    params['external_request_id'] = str(speak.get('request_id'))
                if speak.get('chat_id') is not None:
                    try:
                        params['chat_id'] = int(speak.get('chat_id'))
                    except (TypeError, ValueError):
                        pass
            elif speak is not None:
                params['speak'] = bool(speak)
            self._send_command_to_agent('process_text_input', params)
        signal_manager.send_text_input.connect(on_send_text_input)

        # R15: integration message bus — persist (telegram thread_id → chat_id) when routing inbound text
        try:
            from distr.core.integrations.bus import get_integration_message_bus

            bus = get_integration_message_bus()

            def _integration_bus_text_sink(text, is_telegram=False, uploaded_image_path=None, speak=None):
                signal_manager.send_text_input.emit(
                    text, is_telegram, uploaded_image_path, speak
                )

            bus.set_text_sink(_integration_bus_text_sink)

            def _integration_bus_chat_id_provider():
                cm = getattr(self, "chat_manager", None)
                if cm is None:
                    return None
                try:
                    return cm.get_current_chat()
                except Exception:
                    return None

            bus.set_chat_id_provider(_integration_bus_chat_id_provider)

            def _integration_bus_chat_id_validator(chat_id):
                try:
                    from distr.core.db import Chat, get_session
                    from distr.core.workflow.development_threads import resolve_conversational_chat_id

                    with get_session() as db:
                        return resolve_conversational_chat_id(db, chat_id) is not None
                except Exception:
                    logger.debug("Integration message bus chat validation failed", exc_info=True)
                    return False

            if hasattr(bus, "set_chat_id_validator"):
                bus.set_chat_id_validator(_integration_bus_chat_id_validator)
            logger.info("Integration message bus wired (text sink + chat_id provider)")
        except Exception as e:
            logger.warning("Failed to wire integration message bus: %s", e)

        # Speaker enabled state signals
        signal_manager.set_speaker_enabled.connect(
            lambda enabled: self._send_command_to_agent('set_speaker_enabled', {'enabled': enabled})
        )
        
        # Chat change signals - send to agent process so LLM service can update context; persist so web UI can show "in agent"
        def on_current_chat_changed(chat_id):
            # Agent-originated current_chat_changed is UI-notification only; do not echo back.
            if self._suppress_current_chat_relay:
                return
            if not self._chat_id_exists(chat_id):
                logger.warning(
                    "current_chat_changed: rejected non-Chat surface id=%s",
                    chat_id,
                )
                return
            try:
                settings = load_settings_from_db()
                settings['agent_current_chat_id'] = chat_id
                settings['last_chat_id'] = chat_id
                save_settings_to_db(settings)
            except Exception as e:
                logger.warning(f"Failed to persist agent_current_chat_id: {e}")
            logger.info("current_chat_changed: sending hot-swap command for chat_id=%s", chat_id)
            # Hot-swap LLM/TTS/context in the running agent — no process restart needed.
            # The _cmd_current_chat_changed handler does a single DB read and orchestrates
            # LLM swap, TTS swap, agent identity, and history load in deterministic order.
            self._send_command_to_agent('current_chat_changed', {'chat_id': chat_id})
        signal_manager.current_chat_changed.connect(on_current_chat_changed)

        # Oracle right-click "New Chat" (and other desktop chat switches) update ChatManagerCore
        # but previously did not notify the agent subprocess — voice/PTT kept writing to the old chat.
        if getattr(self, "chat_manager", None):
            try:
                self.chat_manager.current_chat_changed.disconnect(
                    signal_manager.current_chat_changed.emit
                )
            except (TypeError, RuntimeError):
                pass
            self.chat_manager.current_chat_changed.connect(
                signal_manager.current_chat_changed.emit
            )
            logger.info(
                "Connected chat_manager.current_chat_changed to agent hot-swap relay"
            )
        
        # Model hot-reload signal - send hot_swap_llm command to running agent (no process restart)
        def on_model_hot_reload(provider, model_name, chat_id=None):
            logger.info("App received model_hot_reload: %s / %s / chat_id=%s", provider, model_name, chat_id)
            self._send_command_to_agent('hot_swap_llm', {
                'provider': provider or 'Ollama',
                'model_name': model_name or '',
                'chat_id': chat_id,
            })
        signal_manager.model_hot_reload.connect(on_model_hot_reload)
        logger.info("Connected model_hot_reload signal to hot_swap_llm command")

        def on_voice_hot_reload(voice_provider, voice_model):
            logger.info(
                "App received voice_hot_reload: provider=%s model=%s",
                voice_provider,
                voice_model,
            )
            self._send_command_to_agent('hot_swap_tts', {
                'voice_provider': voice_provider or 'kokoro',
                'voice_model': voice_model or '',
            })
        signal_manager.voice_hot_reload.connect(on_voice_hot_reload)
        logger.info("Connected voice_hot_reload signal to hot_swap_tts command")

        def on_tool_settings_refreshed():
            logger.info("App received tool_settings_refreshed — refreshing live agent tool settings")
            self._send_command_to_agent('refresh_tool_settings', {})
        signal_manager.tool_settings_refreshed.connect(on_tool_settings_refreshed)
        
        # Speak text directly signal - send text to agent for TTS
        def on_speak_text_directly(text):
            logger.info(f"App received speak_text_directly signal: '{text}'")
            from distr.core.turn_runtime.arbiter import submit_speech as submit_arbiter_speech
            submit_arbiter_speech(self, {"text": text, "speech_source": "user_requested"})
        def on_background_speech(text, source):
            from distr.core.speech_turn_gate import submit_background
            submit_background(self, {"text": text, "speech_source": source})
        signal_manager.background_speech_requested.connect(on_background_speech)
        signal_manager.speak_text_directly.connect(on_speak_text_directly)
        logger.info("Connected speak_text_directly signal to agent command queue")
        
        # Connect play_action_by_id and play_action_by_name signals to service
        def on_play_action_by_id(action_id):
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                self.action_playback_service.play_action_by_id(action_id)
        signal_manager.play_action_by_id.connect(on_play_action_by_id)

        def on_play_action_by_name(action_name):
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                self.action_playback_service.play_action_by_name(action_name)
        signal_manager.play_action_by_name.connect(on_play_action_by_name)
        logger.info("Connected play_action_by_name signal to action playback service")

        # Connect play_recording_file signal to service
        def on_play_recording_file(recording_filename):
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                self.action_playback_service.play_recording_file(recording_filename)
        signal_manager.play_recording_file.connect(on_play_recording_file)
        logger.info("Connected play_recording_file signal to action playback service")

        # Skin switch flips take effect on the utterance that is already playing
        signal_manager.skin_config_updated.connect(self._on_skin_config_updated_live)
        logger.info("Connected skin_config_updated signal to live voice-player toggling")

        # Notify web chat UI (WebSocket) when a chat is updated (e.g. from PTT/voice)
        def on_chat_updated_notify_web(chat_id):
            try:
                import requests
                from distr.gui.web.server import get_unified_server
                from distr.gui.web.security import INTERNAL_AUTH_HEADER, get_internal_api_token
                server = get_unified_server()
                if server and server.is_running:
                    base = server.get_url()
                    requests.post(
                        f"{base}/api/internal/notify-chat-updated",
                        json={"chat_id": int(chat_id)},
                        headers={INTERNAL_AUTH_HEADER: get_internal_api_token()},
                        timeout=2,
                    )
            except Exception as e:
                logger.debug("Notify web chat_updated failed: %s", e)
        signal_manager.chat_updated.connect(on_chat_updated_notify_web)
        logger.info("Connected chat_updated signal to web WebSocket notify")

        # Real-time stream and message events for web chat (PTT/voice flow)
        self._web_stream_chat_id = None
        self._web_stream_token_buffer = []
        self._web_stream_flush_timer = None
        self._web_chat_event_queue = Queue(maxsize=1000)
        self._web_chat_event_worker_started = False

        def _ensure_web_chat_event_worker():
            if getattr(self, "_web_chat_event_worker_started", False):
                return
            self._web_chat_event_worker_started = True

            def _worker():
                from distr.gui.web.routes.chat import publish_chat_event_threadsafe

                while True:
                    payload, queued_at = self._web_chat_event_queue.get()
                    try:
                        queue_wait = time.monotonic() - queued_at
                        if queue_wait >= 0.500:
                            logger.warning(
                                "[UI WATCHDOG] Web chat event waited %.3fs in bridge queue "
                                "(event=%s remaining=%d)",
                                queue_wait,
                                payload.get("event") or payload.get("type"),
                                self._web_chat_event_queue.qsize(),
                            )
                        post_started = time.monotonic()
                        future = publish_chat_event_threadsafe(payload)
                        future.result(timeout=2)
                        if future.done():
                            post_elapsed = time.monotonic() - post_started
                            if post_elapsed >= 0.250:
                                logger.warning(
                                    "[UI WATCHDOG] Slow web chat event delivery: event=%s elapsed=%.3fs",
                                    payload.get("event") or payload.get("type"),
                                    post_elapsed,
                                )
                    except Exception as e:
                        logger.debug("Notify web chat event failed: %s", e)
                    finally:
                        self._web_chat_event_queue.task_done()

            threading.Thread(target=_worker, daemon=True, name="web-chat-event-bridge").start()

        def _post_chat_event(payload):
            """Queue chat events for ordered delivery to the web UI."""
            _ensure_web_chat_event_worker()
            depth = self._web_chat_event_queue.qsize()
            if depth >= 25 and (depth == 25 or depth % 50 == 0):
                logger.warning(
                    "[UI WATCHDOG] Web chat event bridge backlog: queued=%d next_event=%s",
                    depth,
                    (payload or {}).get("event") or (payload or {}).get("type"),
                )
            item = (dict(payload or {}), time.monotonic())
            try:
                self._web_chat_event_queue.put_nowait(item)
            except Full:
                event_name = item[0].get("event") or item[0].get("type")
                logger.error(
                    "[UI WATCHDOG] Web chat event bridge full; event=%s chat_id=%s",
                    event_name,
                    item[0].get("chat_id"),
                )
                # Never lose terminal state. Scheduling it directly may overtake
                # stale tokens, which is preferable to leaving the UI streaming.
                if event_name in {"stream_finished", "stream_error"}:
                    try:
                        from distr.gui.web.routes.chat import publish_chat_event_threadsafe
                        publish_chat_event_threadsafe(item[0])
                    except Exception as exc:
                        logger.error("Failed direct terminal chat event delivery: %s", exc)

        def _flush_stream_tokens():
            """Flush buffered stream tokens as one batched POST."""
            self._web_stream_flush_timer = None
            buf = getattr(self, "_web_stream_token_buffer", [])
            if not buf:
                return
            self._web_stream_token_buffer = []
            cid = getattr(self, "_web_stream_chat_id", None)
            if cid is not None:
                combined = "".join(buf)
                if combined:
                    from distr.core.agent.services.llm.text_utils import (
                        redact_filesystem_paths_for_conversation,
                    )

                    combined = redact_filesystem_paths_for_conversation(combined)
                    _post_chat_event({"event": "stream_token", "chat_id": cid, "token": combined})

        def on_chat_message_added_web(chat_id, role, content, chat_row_id):
            c = content or ""
            if role == "assistant":
                from distr.core.agent.services.llm.text_utils import (
                    redact_filesystem_paths_for_conversation,
                )

                c = redact_filesystem_paths_for_conversation(c)
            _post_chat_event({
                "event": "message_added",
                "chat_id": int(chat_id),
                "role": role,
                "content": c,
                "chat_row_id": chat_row_id,
                "timestamp": int(time.time() * 1000),
            })
        signal_manager.chat_message_added.connect(on_chat_message_added_web)

        def on_chat_stream_started_web(chat_id):
            self._web_stream_chat_id = int(chat_id)
            self._web_stream_token_buffer = []
            if self._web_stream_flush_timer is not None:
                self._web_stream_flush_timer.stop()
                self._web_stream_flush_timer = None
            _post_chat_event({"event": "stream_started", "chat_id": self._web_stream_chat_id})
        signal_manager.chat_stream_started.connect(on_chat_stream_started_web)

        def on_chat_stream_token_web(token):
            cid = getattr(self, "_web_stream_chat_id", None)
            if cid is not None and token:
                self._web_stream_token_buffer.append(token)
                # Flush on the token itself, not on a timer. The timer only fired
                # after generation finished, so the browser received the whole
                # reply as ONE frame and could never render it progressively.
                _flush_stream_tokens()
        signal_manager.chat_stream_token.connect(on_chat_stream_token_web)

        def on_agent_reply_progress_web(data):
            # Another agent replying while the orchestrator waits: surface it in the
            # web chat so the user sees progress instead of a frozen turn.
            try:
                _post_chat_event({
                    "event": "agent_reply_progress",
                    "chat_id": getattr(self, "_web_stream_chat_id", None),
                    **(dict(data) if isinstance(data, dict) else {}),
                })
            except Exception:
                logger.debug("agent reply progress forward failed", exc_info=True)
        signal_manager.agent_reply_progress.connect(on_agent_reply_progress_web)

        def on_chat_stream_finished_web(chat_id):
            active_cid = getattr(self, "_web_stream_chat_id", None)
            resp_text = getattr(self, '_last_stream_response_text', None)
            if active_cid is None and not (resp_text or "").strip():
                self._last_stream_response_text = None
                logger.debug("Ignoring empty chat_stream_finished with no active web stream (chat_id=%s)", chat_id)
                return
            if self._web_stream_flush_timer is not None:
                self._web_stream_flush_timer.stop()
                self._web_stream_flush_timer = None
            _flush_stream_tokens()
            self._web_stream_chat_id = None
            evt = {"event": "stream_finished", "chat_id": int(chat_id)}
            # Include response_text so the web UI can replace streamed content
            # (e.g. strip <tool_call> blocks that were partially streamed)
            if resp_text is not None:
                evt["response_text"] = resp_text
                self._last_stream_response_text = None
            _post_chat_event(evt)
        signal_manager.chat_stream_finished.connect(on_chat_stream_finished_web)

        def on_chat_stream_error_web(error):
            cid = getattr(self, "_web_stream_chat_id", None)
            # Flush any buffered tokens before sending error
            if self._web_stream_flush_timer is not None:
                self._web_stream_flush_timer.stop()
                self._web_stream_flush_timer = None
            _flush_stream_tokens()
            self._web_stream_chat_id = None
            if cid:
                try:
                    from distr.core.chat_turns import latest_active_turn_id, terminal_turn

                    turn_id = latest_active_turn_id(int(cid))
                    if turn_id is not None:
                        terminal_turn(
                            int(cid),
                            "turn_failed",
                            turn_id=turn_id,
                            summary=str(error),
                        )
                except Exception:
                    logger.debug("Could not persist failed chat turn", exc_info=True)
            _post_chat_event({"event": "stream_error", "chat_id": int(cid) if cid else None, "error": str(error)})
        signal_manager.chat_stream_error.connect(on_chat_stream_error_web)

        def on_transcription_progress_web(chat_id, status_text, done, clear_live_preview=False, discard_live_preview=False):
            try:
                _post_chat_event({
                    "event": "transcription_progress",
                    "chat_id": int(chat_id),
                    "status": status_text or "",
                    "done": bool(done),
                    "clear_live_preview": bool(clear_live_preview),
                    "discard_live_preview": bool(discard_live_preview),
                })
            except Exception:
                pass
        signal_manager.transcription_progress.connect(on_transcription_progress_web)

        def on_tool_executed_web(payload):
            try:
                body = dict(payload or {})
                if body.get("chat_id") is None:
                    return
                body["event"] = "tool_executed"
                body["chat_id"] = int(body["chat_id"])
                _post_chat_event(body)
            except Exception:
                pass
        signal_manager.tool_executed.connect(on_tool_executed_web)

        def on_workflow_event_web(payload):
            try:
                body = dict(payload or {})
                if body.get("chat_id") is None:
                    return
                body["event"] = "workflow_event"
                body["chat_id"] = int(body["chat_id"])
                _post_chat_event(body)
            except Exception:
                pass
        signal_manager.workflow_event.connect(on_workflow_event_web)
        logger.info("Connected chat stream/message/tool execution signals to web WebSocket notify")

        # Web routes -> main thread: hot-swap LLM in running agent, then send message.
        # No timers, no pending state, no reload locks. Commands go immediately via command_queue.

        def on_web_send_to_agent_requested(
            chat_id, message, speak, provider=None, model_name=None, options=None
        ):
            """Send message to agent. load-in-agent already ran current_chat_changed; just send the text."""
            try:
                opts = options if isinstance(options, dict) else {}
                intake_context = opts.get("work_intake")
                if not isinstance(intake_context, dict):
                    intake_context = {}
                if self._route_explicit_work_intake(
                    chat_id,
                    message,
                    source="web",
                    intake_context=intake_context,
                ):
                    return
                speak_bool = coerce_speak_enabled(speak, default=True)
                origin_surface = str(opts.get('origin_surface') or '').strip().lower()
                params = {
                    'text': message,
                    'speak': False if origin_surface == 'remote' else speak_bool,
                    'chat_id': chat_id,
                }
                if provider:
                    params['provider'] = provider
                if model_name:
                    params['model_name'] = model_name
                if origin_surface == 'remote':
                    params['is_telegram'] = True
                    params['external_surface'] = 'remote'
                    if opts.get('origin_request_id'):
                        params['external_request_id'] = str(opts['origin_request_id'])
                    if opts.get('input_type') in ('text', 'voice'):
                        params['telegram_input_type'] = str(opts['input_type'])
                if intake_context.get("intake_uid"):
                    params["work_intake_uid"] = str(intake_context["intake_uid"])
                mgr = getattr(self, 'telegram_manager', None)
                if origin_surface != 'remote' and speak_bool and mgr is not None:
                    from distr.core.integrations.telegram.remote_tts_delivery import (
                        has_live_pending_remote_context,
                    )

                    # The remote API relay creates an exact response context
                    # before invoking this web route. Mere recent remote-page
                    # activity must not relabel an ordinary browser chat turn.
                    if has_live_pending_remote_context(mgr):
                        params['is_telegram'] = True
                if opts.get('skip_user_persist'):
                    params['skip_user_persist'] = True
                if opts.get('uploaded_image_path'):
                    params['uploaded_image_path'] = str(opts['uploaded_image_path'])
                if opts.get('automation_run_id') is not None:
                    params['automation_run_id'] = int(opts['automation_run_id'])
                if opts.get('automation_name'):
                    params['automation_name'] = str(opts['automation_name'])
                # Sending a message is a barge-in: flush whatever is still playing
                # so the reply is not queued behind speech the user has moved on
                # from. Sent through the same command queue as the turn so the
                # interrupt is guaranteed to land before process_text_input.
                if origin_surface != 'remote':
                    self._send_command_to_agent('interrupt_tts', {})
                # Pass speak_bool directly into process_text_input so process_chat_input applies it
                # as a per-request override — no separate set_speaker_enabled needed, and no second
                # current_chat_changed that would create a new LLM service after set_speaker_enabled ran.
                self._send_command_to_agent('process_text_input', params)
                logger.info(
                    "Web send-to-agent: process_text_input for chat_id=%s (speak_raw=%r speak_bool=%s)",
                    chat_id,
                    speak,
                    speak_bool,
                )
            except Exception as e:
                logger.error("Web send-to-agent slot failed: %s", e, exc_info=True)
        signal_manager.web_send_to_agent_requested.connect(on_web_send_to_agent_requested)

        def on_web_create_chat_emits_requested(
            chat_id,
            first_message,
            speak,
            provider=None,
            model_name=None,
            voice_provider=None,
            voice_model=None,
        ):
            try:
                if self._route_explicit_work_intake(chat_id, first_message, source="web"):
                    return
                speak_bool = coerce_speak_enabled(speak, default=True)
                # Interrupt only if playback is actually active; sending interrupt_tts when idle can
                # race with first-response TTS on new chats and suppress audible output.
                player_active = bool(
                    hasattr(self, 'player_window')
                    and self.player_window
                    and self.player_window.isVisible()
                )
                if player_active:
                    self._send_command_to_agent('interrupt_tts', {})
                # Send initial message as part of current_chat_changed so the agent processes
                # it only after chat/model/voice swap + context load complete.
                self._send_command_to_agent('current_chat_changed', {
                    'chat_id': chat_id,
                    'initial_message': first_message,
                    'initial_speak': speak_bool,
                    'skip_user_persist': True,
                })
                logger.info(
                    "Web create-chat: queued %scurrent_chat_changed(initial_message) for chat_id=%s "
                    "(speak_raw=%r speak_bool=%s skip_user_persist=True)",
                    "interrupt_tts + " if player_active else "",
                    chat_id,
                    speak,
                    speak_bool,
                )
            except Exception as e:
                logger.error("Web create-chat emits slot failed: %s", e, exc_info=True)
        signal_manager.web_create_chat_emits_requested.connect(on_web_create_chat_emits_requested)
        logger.info("Connected web_send_to_agent_requested and web_create_chat_emits_requested (direct command sends, no timers)")

        def on_web_load_chat_in_agent_requested(chat_id):
            """Hot-swap agent to a different chat without restarting the process."""
            try:
                from distr.core.chat_sidebar import restore_chat_skin
                restore_chat_skin(int(chat_id))
                self._send_command_to_agent('interrupt_tts', {})
                self._send_command_to_agent('current_chat_changed', {'chat_id': chat_id})
                logger.info("Web load-in-agent: queued interrupt_tts + current_chat_changed for chat_id=%s", chat_id)
            except Exception as e:
                logger.error("Web load-in-agent slot failed: %s", e, exc_info=True)
        signal_manager.web_load_chat_in_agent_requested.connect(on_web_load_chat_in_agent_requested)
        logger.info("Connected web_load_chat_in_agent_requested (direct command sends, no process restart)")
        signal_manager.web_chat_compacted.connect(
            lambda chat_id: self._send_command_to_agent('refresh_compacted_chat', {'chat_id': chat_id}, ensure_alive=False)
        )

        def on_web_load_chat_and_process_requested(chat_id, message, speak, skip_user_persist):
            """Load chat history, then process one orchestrator prompt in deterministic order."""
            try:
                if self._route_explicit_work_intake(chat_id, message, source="web"):
                    return
                player_active = bool(
                    hasattr(self, "player_window")
                    and self.player_window
                    and self.player_window.isVisible()
                )
                if player_active:
                    self._send_command_to_agent("interrupt_tts", {})
                self._send_command_to_agent(
                    "current_chat_changed",
                    {
                        "chat_id": int(chat_id),
                        "initial_message": (message or "").strip(),
                        "initial_speak": coerce_speak_enabled(speak, default=True),
                        "skip_user_persist": bool(skip_user_persist),
                    },
                )
                logger.info(
                    "Web load-chat-and-process: chat_id=%s message_len=%s skip_user_persist=%s",
                    chat_id,
                    len((message or "")),
                    bool(skip_user_persist),
                )
            except Exception as e:
                logger.error("Web load-chat-and-process slot failed: %s", e, exc_info=True)

        signal_manager.web_load_chat_and_process_requested.connect(
            on_web_load_chat_and_process_requested
        )
        logger.info("Connected web_load_chat_and_process_requested")

        # Workflow completion → system activity on chat timeline + optional Telegram
        def on_workflow_finished(session_id, summary):
            try:
                self._deliver_workflow_finished_report(session_id, summary)
            except Exception as e:
                logger.error("Workflow finished handler failed for session %d: %s", session_id, e, exc_info=True)
        signal_manager.workflow_finished.connect(on_workflow_finished)
        logger.info("Connected workflow_finished signal to system activity delivery")

    def _send_workflow_report_to_telegram(self, session_id, report_text):
        """Queue a concise completion report when no terminal run notice covers it."""
        manager = getattr(self, "telegram_manager", None)

        clean = (report_text or "").strip()
        if not clean:
            return
        if self._workflow_report_is_automation(clean):
            logger.info(
                "Workflow finished: suppressing Telegram report for automation session %s",
                session_id,
            )
            return
        run_id = self._workflow_report_run_metadata(clean).get("run_id")
        if run_id:
            from distr.core.telegram_run_record import has_run_notice

            if has_run_notice([f"run:{run_id}"], kinds={"success", "failure"}):
                return
        # Keep Telegram completion readable; full step details remain in workflow history.
        lines = [line.strip() for line in clean.splitlines() if line.strip()]
        head = lines[0] if lines else "Workflow finished."
        step_lines = [line for line in lines if line[:2].strip(" .").isdigit()][:3]
        body = "\n".join(step_lines)
        if body:
            msg = f"{head}\n\n{body}"
        else:
            msg = head
        if len(msg) > 900:
            msg = msg[:897].rstrip() + "..."
        decision = HumanEngagementService(
            telegram_manager=manager,
            allow_telegram=True,
        ).decide(EngagementIntent(
            source="workflow",
            surface="telegram",
            kind="workflow_report",
            priority="normal",
            subject_type="workflow_session",
            subject_id=str(session_id),
            state_fingerprint=msg,
            body=msg,
        ))
        if not decision.should_send:
            return
        outbound_text = decision.final_text or decision.final_voice_text or msg
        if run_id:
            from distr.core.incoming.telegram_updates import queue_ticket_workflow_report

            if queue_ticket_workflow_report(run_id, outbound_text):
                return
        if manager is None:
            return
        try:
            # The sender binds the recipient and holds the queue while offline.
            manager.send_to_telegram(text=outbound_text)
        except TypeError:
            manager.send_to_telegram(outbound_text)
        except Exception as exc:
            logger.debug(
                "Workflow finished: failed to send Telegram report for session %s: %s",
                session_id,
                exc,
                exc_info=True,
            )
