from PySide6.QtCore import QObject, Signal
import time
import threading
import warnings
import logging

logger = logging.getLogger(__name__)

class SignalManager(QObject):

    # Player window signals
    show_player_window = Signal()
    hide_player_window = Signal()
    reset_player_window = Signal()

    # Player control signals
    player_play = Signal()   # Start/play animation
    player_pause = Signal()  # Pause animation
    player_stop = Signal()   # Stop and reset animation

    stop_sound_player = Signal()

    # Oracle signals
    hide_oracle = Signal()
    show_oracle = Signal()
    change_oracle = Signal()
    change_oracle_previous = Signal()
    direct_oracle_change = Signal(str)
    # A skin's skin.json was edited in Settings > Skins; the active avatar
    # should re-read it without forcing a full skin switch.
    skin_config_updated = Signal(str)
    # Player-size controls changed: {"proportion", "px", "locked"}.
    voice_player_scale_changed = Signal(dict)
    oracle_position_changed = Signal(str)  # Emits position name (e.g., "Top Left")
    oracle_size_changed = Signal(int)

    # Transcription control
    is_transcribing = Signal(bool)

    enable_tray = Signal()
    disable_tray = Signal()

    enable_hands_free = Signal()
    disable_hands_free = Signal()
    hands_free_mode_changed = Signal(bool)
    # Another agent's progress while we wait on an agent-to-agent reply:
    # {type: start|token|done, agent_id, agent_name, text?}
    agent_reply_progress = Signal(dict)
    hands_free_command_requested = Signal(bool, bool)

    # Push-to-talk signals (GUI -> Agent requests)
    push_to_talk_start = Signal()
    push_to_talk_stop = Signal()

    # Interrupt TTS signal (GUI -> Agent request)
    interrupt_tts = Signal()
    chat_cancel_requested = Signal(int, int)

    # A deliberate read-aloud (About "Read about") finished playing. The player
    # signals are not emitted for direct speech, so the button never reset.
    read_aloud_finished = Signal()

    # STT state signals (Agent -> GUI confirmations)
    stt_ready = Signal()            # STT service fully initialized - safe to use PTT
    stt_capture_started = Signal()  # STT started capturing audio (PTT active)
    stt_capture_stopped = Signal()  # STT stopped capturing audio (PTT released)
    stt_hands_free_glow_on = Signal()
    stt_hands_free_glow_off = Signal()

    # Dictation signals (Agent -> GUI)
    dictation_started = Signal()
    dictation_stopped = Signal()
    dictation_processing_started = Signal()
    dictation_processing_finished = Signal()

    # Dictation hotkey signals (GUI hotkey -> Agent)
    dictation_hotkey_pressed = Signal()
    dictation_hotkey_released = Signal()
    ticket_dictation_hotkey_pressed = Signal()
    ticket_dictation_hotkey_released = Signal()

    # Shortcut settings changed (web/native settings -> live hotkey listeners)
    shortcut_settings_changed = Signal()
    # Non-conversational LLM / tool settings changed (Vision, Coding, Image, Video, Computer Use)
    tool_settings_refreshed = Signal()

    # Voice/action handler signals
    voice_set_is_listening = Signal(bool)

    # Chat signals
    chat_created = Signal(int)
    chat_updated = Signal(int)
    chat_cleared = Signal(int)
    chat_deleted = Signal(int)
    current_chat_changed = Signal(int)
    agent_context_updated = Signal(int)  # Chat ID when agent context (model/voice/persona) should sync
    tool_executed = Signal(object)  # dict payload: {chat_id, tool_name, args_summary, result_summary, status, timestamp}
    workflow_event = Signal(object)  # dict payload: durable chat timeline event for workflow/subagent progress

    exit_app = Signal()
    restart_app = Signal()
    show_about_window = Signal()

    # Telegram connection signals
    telegram_connected = Signal(str, str, int)  # (short_code, app_user_id, telegram_user_id)

    trigger_new_chat = Signal()

    # Chat streaming signals
    chat_stream_started = Signal(int)
    chat_stream_token = Signal(str)
    chat_stream_finished = Signal(int)
    chat_stream_error = Signal(str)
    chat_message_added = Signal(int, str, str, object)  # chat_id, role, content, persisted row id
    typing_indicator_changed = Signal(bool)
    # chat_id, status_text, done, clear_live_preview, discard_live_preview
    transcription_progress = Signal(int, str, bool, bool, bool)

    # Chat input signals (GUI -> Agent)
    # (text, is_telegram, uploaded_image_path, speak=None)
    send_text_input = Signal(str, bool, str, object)

    # Workflow execution signals
    step_waiting_for_feedback = Signal(int, int, int, str)            # step_id, workflow_id, run_id, result_text
    workflow_finished = Signal(int, str)                              # session_id, summary
    workflow_run_all_requested = Signal(int, object, object, str)     # session_id, steps_data, run_id, session_type
    workflow_execute_step_requested = Signal(int, int, str, object)   # step_id, session_id, instruction, chat_id
    workflow_cancel_requested = Signal(int)                           # session_id
    workflow_skip_step_requested = Signal(int)                        # session_id
    workflow_continue_requested = Signal(int, str)                    # session_id, optional_input

    # Deprecated step_runner_* signal names are forwarded to the workflow_*
    # signals above via __getattr__. They will be removed after one release cycle.
    # See _DEPRECATED_SIGNAL_ALIASES below.
    set_speaker_enabled = Signal(bool)

    # Web routes -> main thread
    web_send_to_agent_requested = Signal(int, str, bool, object, object, object)
    web_create_chat_emits_requested = Signal(int, str, bool, object, object, object, object)
    web_load_chat_in_agent_requested = Signal(int)
    web_chat_compacted = Signal(int)
    web_load_chat_and_process_requested = Signal(int, str, bool, bool)

    # EULA
    eula_accepted = Signal()

    # Action recording signals
    action_recording_started = Signal(int)       # action_id when recording starts
    action_recording_stopped = Signal(int)       # action_id when recording stops

    # Action playback signals
    action_playback_finished = Signal()          # playback completed naturally
    action_playback_stopped = Signal(str)        # playback stopped/failed (reason)
    start_action_recording = Signal()            # Request to start recording
    start_action_recording_with_id = Signal(int)
    start_action_recording_with_title = Signal(str)
    stop_action_recording = Signal()             # Request to stop recording
    waiting_for_action_name = Signal(int)
    set_action_name = Signal(int, str)
    action_recording_cancelled = Signal(int)

    # Action signals
    action_created = Signal(int)
    play_action_by_id = Signal(int)
    play_action_by_name = Signal(str)
    play_recording_file = Signal(str)
    speak_text_directly = Signal(str)
    background_speech_requested = Signal(str, str)

    # Step recording signals
    start_step_recording = Signal(int)   # step_id to start recording for
    stop_step_recording = Signal()
    step_recording_started = Signal(int)
    step_recording_stopped = Signal(int)

    # Workflow signals
    workflow_created = Signal(int)
    workflow_updated = Signal(int)
    workflow_deleted = Signal(int)
    workflow_node_created = Signal(int, str)
    workflow_node_updated = Signal(int, str)
    workflow_node_deleted = Signal(int, str)
    workflow_reload_required = Signal(int)

    # Agent reload
    reload_agent = Signal()
    agent_reload_started = Signal()  # Notification only: do not connect to reload_agent_session

    # Model hot-reload (change LLM model without restarting whole agent)
    model_hot_reload = Signal(str, str, object)  # provider, model_name, chat_id

    # Voice hot-reload (change TTS voice without restarting whole agent)
    voice_hot_reload = Signal(str, str)  # voice_provider, voice_model

    # Audio settings signals
    playback_speed_changed = Signal(float)
    speech_volume_changed = Signal(int)       # 0-100
    vad_threshold_changed = Signal(int)       # 0-100
    bargein_mode_changed = Signal(str)        # 'smart' | 'always' | 'off'
    elevenlabs_voice_settings_changed = Signal(float, float, float, bool)
    audio_devices_changed = Signal(str, str)  # input_device, output_device
    audio_device_lists_updated = Signal(list, list)  # newly_added_outputs, newly_added_inputs
    stt_model_changed = Signal(str)

    # Files indexed notification
    files_indexed = Signal(str)

    # Mapping of deprecated step_runner_* signal names to their workflow_* replacements.
    # Kept for one release cycle to allow consumers to migrate.
    _DEPRECATED_SIGNAL_ALIASES = {
        "step_runner_run_all_requested": "workflow_run_all_requested",
        "step_runner_execute_requested": "workflow_execute_step_requested",
        "step_runner_cancel_requested": "workflow_cancel_requested",
        "step_runner_skip_step_requested": "workflow_skip_step_requested",
        "step_runner_continue_requested": "workflow_continue_requested",
    }

    def __getattr__(self, name: str):
        new_name = SignalManager._DEPRECATED_SIGNAL_ALIASES.get(name)
        if new_name is not None:
            warnings.warn(
                f"Signal '{name}' is deprecated, use '{new_name}' instead. "
                "This alias will be removed in the next release.",
                DeprecationWarning,
                stacklevel=2,
            )
            return getattr(self, new_name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __init__(self):
        super().__init__()
        self._is_transcribing = False
        self._chat_update_lock = False
        self._last_hide_player_window_emit_time = 0.0
        self._hide_player_window_emit_lock = threading.Lock()

    def set_is_transcribing(self, value):
        if self._is_transcribing != value:
            self._is_transcribing = value
            self.is_transcribing.emit(value)

    def get_is_transcribing(self):
        return self._is_transcribing

    def disconnect_all(self):
        for attr_name in dir(self):
            attr = getattr(self, attr_name)
            if isinstance(attr, Signal):
                try:
                    attr.disconnect()
                except TypeError:
                    pass

    def emit_chat_updated(self, chat_id):
        """Emit chat updated signal with recursion prevention"""
        if not self._chat_update_lock:
            try:
                self._chat_update_lock = True
                self.chat_updated.emit(chat_id)
            finally:
                self._chat_update_lock = False

    def emit_hide_player_window(self):
        """Emit hide_player_window signal with atomic duplicate prevention"""
        with self._hide_player_window_emit_lock:
            current_time = time.time()
            if current_time - self._last_hide_player_window_emit_time < 0.5:
                return
            self._last_hide_player_window_emit_time = current_time
        self.hide_player_window.emit()

signal_manager = SignalManager()


# Module-level event queue reference, set by AgentSession at startup.
# Used by speak_text_directly_event_queue() to route TTS text to the main process
# when running in the agent subprocess. Qt signals don't cross process boundaries,
# and without a running Qt event loop, cross-thread signal delivery is unreliable.
# The multiprocessing Queue (event_queue) works reliably across threads and processes.
_agent_event_queue = None
_last_speak_text = ""
_last_speak_source = "user_requested"
_last_speak_ts = 0.0
_speak_dedup_lock = threading.Lock()


def set_agent_event_queue(event_queue):
    """Set the event queue reference for the agent subprocess.

    Called by AgentSession during startup so that speak_text_directly_event_queue()
    can route TTS text through the event_queue instead of relying on Qt signals.
    """
    global _agent_event_queue
    _agent_event_queue = event_queue


def get_agent_event_queue():
    """Return the registered agent event queue, if one is available."""
    return _agent_event_queue


def speak_text_directly_event_queue(text: str, *, source: str = "user_requested") -> bool:
    """Emit speak_text_directly through event_queue (preferred) or signal_manager (fallback).

    In the agent subprocess, Qt signals don't reach the main process.
    Use this instead of signal_manager.speak_text_directly.emit() from any code
    that runs in the agent subprocess (tools, LLM service, workflows, etc.).
    """
    global _agent_event_queue, _last_speak_text, _last_speak_ts, _last_speak_source
    message = (text or "").strip()
    if not message:
        return False
    # Guardrail: suppress duplicate short-burst speaks to avoid double confirmations.
    with _speak_dedup_lock:
        now = time.time()
        if message == _last_speak_text and source == _last_speak_source and (now - _last_speak_ts) < 1.0:
            return True
        accepted = False
        if _agent_event_queue is not None:
            # The main process drains this queue on the Qt thread.
            try:
                _agent_event_queue.put(('speak_text_directly', {'text': message, **({'speech_source': source} if source != 'user_requested' else {})}), block=False)
                accepted = True
            except Exception:
                logger.warning("Could not queue direct speech", exc_info=True)
        if not accepted:
            try:
                # Emitting an unconnected Qt signal silently discards speech.
                speech_signal = signal_manager.background_speech_requested if source.startswith("background:") else signal_manager.speak_text_directly
                if signal_manager.receivers(speech_signal) > 0:
                    if source.startswith("background:"):
                        speech_signal.emit(message, source)
                    else:
                        speech_signal.emit(message)
                    accepted = True
            except Exception:
                logger.warning("Could not dispatch direct speech", exc_info=True)
        if accepted:
            _last_speak_text = message
            _last_speak_source = source
            _last_speak_ts = now
        return accepted
