"""Production Start/Stop runtime bridge for the Live Eyes & Ears floating panel.

Connects ``LiveDesktopPanel`` to:
- Explicitly selected pinned display capture (fail-closed, no fallback)
- Explicitly selected microphone 16 kHz mono PCM16 stream
- Optional Mac system audio (48 kHz stereo ScreenCaptureKit helper downmixed to 16 kHz mono)
- 24 kHz mono PCM16 voice output sink with instant barge-in / interruption flush and clean Stop
- Provider-swappable live S2S sessions via ``create_live_s2s_session``
- Background ``run_live_desktop`` asyncio loop with Qt signal marshaling
- Pinned-display action coordinate mapping (offsetting into non-primary display bounds, fail-closed)
- Interruptible CONFIRM verdict prompt defaulting to deny on cancel / interrupt / Stop
- Transparent click-through visual overlay (``CopilotAnnotationState`` / ``create_qt_copilot_overlay``)
- Physical human mouse yield monitoring (``MouseYieldMonitor``) during desktop control
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
import inspect
from io import BytesIO
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from typing import Any, Optional

import numpy as np
from PIL import Image
from PySide6 import QtCore, QtGui, QtWidgets

from distr.core.agent.services.live.gemini_live_desktop import (
    DESKTOP_LIVE_FUNCTION_DECLARATIONS,
    LIVE_DESKTOP_SYSTEM_INSTRUCTION,
)
from distr.core.agent.services.live.browser_tabs import TabRequest, spoken_browser, spoken_tab
from distr.core.agent.services.live.chat_context_bridge import (
    LiveTurnMemoryBuffer,
    build_live_chat_context_block,
    persist_live_turn_to_chat,
    resolve_active_agent_chat_id,
    summarize_live_tool_action,
)
from distr.core.agent.services.live.diagnostic_log import (
    BaseJumpRunRecorder,
    RunGoal,
    build_budget_stop_report,
    canonical_action_kind,
    default_runs_root,
    estimate_text_tokens,
    evaluate_goal_alignment,
    evaluate_pre_action_goal_gate,
    export_run_record,
    extract_run_goal_async,
    is_phatic_non_goal_utterance,
    is_spoken_success_claim,
    resolve_run_budget_limits,
)
from distr.core.agent.services.live.live_control import LiveHistory, WindowControl
from distr.core.agent.services.live.screen_index import BadgeRegistry
from distr.core.agent.services.live.targeting_calibration import run_fiducial_self_test
from distr.core.agent.services.live.target_resolver import (
    LiveTargetResolver,
    _call_configured_cheap_text_model,
    _parse_json_object,
    format_ambiguity_question,
    parse_act_line,
)
from distr.core.agent.services.s2s import create_live_s2s_session, run_live_desktop
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent, OUT_RATE_HZ
from distr.core.capture.live_frames import DisplayUnavailableError
from distr.core.safety.acting_lease import desktop_acting_lease
from distr.core.safety.computer_gate import GateVerdict, SafetyGate
from distr.gui.copilot_overlay import (
    create_qt_live_caption,
    CopilotAnnotationState,
    MouseYieldMonitor,
    create_qt_copilot_overlay,
)
from distr.gui.oracle.live_panel import LiveDisplayOption, LiveMicOption, LiveSessionSelection

logger = logging.getLogger(__name__)


def _sanitize_live_tool_args(args: Any) -> str:
    """Short, safe summary of Live tool args for logs (never typed text or secrets)."""
    if not isinstance(args, Mapping):
        return "{}"
    parts: list[str] = []
    for key in sorted(args.keys(), key=str):
        k = str(key)
        v = args[key]
        lk = k.lower()
        if lk in ("sender", "subject", "text", "content", "value", "password", "secret", "token", "api_key") or "secret" in lk or "password" in lk:
            parts.append(f"{k}_len={len(str(v or ''))}")
        elif lk in ("display_bounds",):
            continue
        elif isinstance(v, (int, float, bool)) or v is None:
            parts.append(f"{k}={v}")
        elif isinstance(v, str):
            parts.append(f"{k}={v[:40]!r}")
        else:
            parts.append(f"{k}=<{type(v).__name__}>")
    return "{" + ", ".join(parts) + "}"


def _log_live_tool_call(
    tool_name: Any,
    args: Any,
    via: str,
    res: Any,
    started: float,
    *,
    error: Optional[BaseException] = None,
) -> None:
    """INFO log for one Decisions Live tool call: name, safe args, path, result, elapsed."""
    elapsed_ms = (time.monotonic() - started) * 1000.0
    if error is not None:
        status = f"error={type(error).__name__}: {str(error)[:200]}"
    elif isinstance(res, Mapping) and (res.get("ok") is False or res.get("error")):
        status = f"error={str(res.get('error') or res.get('reason') or 'failed')[:200]}"
    elif isinstance(res, Mapping) and res.get("found") is False:
        status = "not_found"
    else:
        status = "ok"
    logger.info(
        "Decisions Live tool call: %s args=%s via=%s result=%s elapsed_ms=%.0f",
        str(tool_name or "").strip().lower(),
        _sanitize_live_tool_args(args),
        via,
        status,
        elapsed_ms,
    )


def downmix_48k_stereo_to_16k_mono(pcm48_stereo: bytes) -> bytes:
    """Convert 48 kHz 2-channel s16le PCM to 16 kHz mono s16le PCM (exact 3:1 decimation)."""
    if not pcm48_stereo:
        return b""
    frame_bytes = 4  # 2 channels * 2 bytes
    usable = (len(pcm48_stereo) // frame_bytes) * frame_bytes
    if usable == 0:
        return b""
    samples = np.frombuffer(pcm48_stereo[:usable], dtype=np.int16).reshape(-1, 2)
    mono48 = ((samples[:, 0].astype(np.int32) + samples[:, 1].astype(np.int32)) // 2).astype(np.int16)
    usable_blocks = (mono48.size // 3) * 3
    if usable_blocks == 0:
        return b""
    mono16 = mono48[:usable_blocks].reshape(-1, 3).mean(axis=1)
    return np.clip(np.rint(mono16), -32768, 32767).astype(np.int16).tobytes()


from distr.gui.oracle.live_display_mapping import (
    PointerConfinementError,
    _AGENT_KEYBOARD_GRACE_S,
    _CLICK_TOOLS,
    _DRAG_TOOLS,
    _KEYBOARD_TOOLS,
    _POINTER_TOOLS,
    _POINT_REQUIRED_TOOLS,
    _RAW_COORD_KEYS,
    _SCROLL_TOOLS,
    _composite_point_to_desktop,
    _display_containing_point,
    _local_norm_for_point,
    _map_composite_action_to_displays,
    _parse_unit_norm,
    _validate_display_mapping,
    compute_union_bounds,
    map_action_to_opted_in_displays,
    map_action_to_pinned_display,
)
from distr.gui.oracle.live_io_helpers import (
    LIVE_READONLY_SYSTEM_INSTRUCTION,
    LiveAudioOutputSink,
    _AgentTtsClauseStreamer,
    _default_mic_stream,
    _default_multi_display_capture,
    _default_pinned_display_capture,
    _default_system_audio_stream,
    _encode_live_frame_payload,
    _resolve_live_api_key,
)


_ACTIVE_LIVE_BRIDGE_LOCK = threading.Lock()
_ACTIVE_LIVE_BRIDGE: Any = None


def hot_apply_active_live_settings(settings: Mapping[str, Any]) -> bool:
    """Hot-apply updated Basejump Live settings to the currently running bridge (no restart needed)."""
    with _ACTIVE_LIVE_BRIDGE_LOCK:
        bridge = _ACTIVE_LIVE_BRIDGE
    if bridge is None or not hasattr(bridge, "apply_live_settings"):
        return False
    try:
        bridge.apply_live_settings(settings)
        return True
    except Exception:
        logger.debug("hot_apply_active_live_settings failed", exc_info=True)
        return False


class LiveDesktopRuntimeBridge(QtCore.QObject):
    """Bridges ``LiveDesktopPanel`` Start/Stop/Interrupt/Confirm to ``run_live_desktop``."""

    event_received = QtCore.Signal(object)  # LiveDuplexEvent
    confirmation_requested = QtCore.Signal(str, str, dict, str)  # req_id, tool_name, args, reason
    confirmation_cleared = QtCore.Signal()
    jank_tagged = QtCore.Signal(dict)  # Layer 3 jank tag payload
    chat_turn_synced = QtCore.Signal(dict)  # Completed Live turn persisted to active agent chat
    native_tts_talking_changed = QtCore.Signal(bool)  # True when native Live PCM audio is speaking
    native_tts_levels = QtCore.Signal(list, list, int)  # (levels, bands, hop_ms) for Oracle lip-sync
    _keyboard_signal = QtCore.Signal(str)
    # Overlay GUI calls requested from a worker thread run on the bridge's (main) thread.
    _overlay_call = QtCore.Signal(object)
    _caption_event = QtCore.Signal(object)  # LiveDuplexEvent, marshalled to the Qt main thread

    def __init__(
        self,
        parent: Optional[QtCore.QObject] = None,
        *,
        session_factory: Optional[Callable[..., Any]] = None,
        api_key_resolver: Optional[Callable[[str], str]] = None,
        display_capture_factory: Optional[Callable[[LiveDisplayOption], Callable[[], Mapping[str, Any]]]] = None,
        display_present_fn: Optional[Callable[[int | str], bool]] = None,
        mic_stream_factory: Optional[Callable[[LiveMicOption, threading.Event], AsyncIterator[bytes]]] = None,
        system_audio_stream_factory: Optional[Callable[[threading.Event], AsyncIterator[bytes]]] = None,
        audio_output_sink_factory: Optional[Callable[[], Any]] = None,
        tool_executor: Optional[Callable[[str, Mapping[str, Any]], Any]] = None,
        safety_gate_factory: Optional[Callable[[], SafetyGate]] = None,
        confirm_action: Optional[Callable[..., Any]] = None,
        overlay_factory: Optional[Callable[[CopilotAnnotationState], Any]] = None,
        pointer_pos_fn: Optional[Callable[[], tuple[int, int]]] = None,
        frame_interval: float = 1.0,
        speak_replies: bool = False,
        tts_route_agent: bool = False,
        agent_tts_speaker: Optional[Callable[[str], Any]] = None,
        agent_tts_interrupter: Optional[Callable[[], Any]] = None,
        background_input: Optional[Any] = None,
        keyboard_monitor_factory: Optional[Callable[[], Any]] = None,
        caption_factory: Optional[Callable[[], Any]] = None,
        require_foreground_approval: bool = True,
        background_only_pointer: bool = False,
        target_resolver: Optional[LiveTargetResolver] = None,
        diagnostic_root_dir: Optional[Any] = None,
        ambiguity_policy: str = "ask",
        goal_llm_caller: Optional[Callable[..., Any]] = None,
        verifier_caller: Optional[Callable[..., Any]] = None,
        goal_gate_enabled: bool = True,
        mandatory_verifier_enabled: bool = True,
        allow_network_llm_gates: Optional[bool] = None,
        socket_lifecycle: Optional[str] = None,
        ptt_gated: Optional[bool] = None,
        open_on_speech: Optional[bool] = None,
        turn_end_idle_s: float = 0.35,
        suspend_socket_on_slow_tool_s: float = 0.0,
        cost_ledger_bind: Optional[Any] = None,
        max_run_cost_usd: Optional[float] = None,
        max_run_steps: Optional[int] = None,
        chat_id: Optional[int] = None,
        chat_context_provider: Optional[Callable[[Optional[int]], str]] = None,
        chat_turn_sink: Optional[Callable[[dict[str, Any]], Any]] = None,
        sync_with_active_chat: Optional[bool] = None,
        startup_calibration: Optional[bool] = None,
    ) -> None:
        super().__init__(parent)
        self._session_factory = session_factory or create_live_s2s_session
        self._api_key_resolver = api_key_resolver or _resolve_live_api_key
        self._display_capture_factory = display_capture_factory
        self._display_present_fn = display_present_fn
        self._mic_stream_factory = mic_stream_factory or _default_mic_stream
        self._system_audio_stream_factory = system_audio_stream_factory or _default_system_audio_stream
        self._audio_output_sink_factory = audio_output_sink_factory
        # Injected fake streams (tests / custom callers) keep their own audio path;
        # only the default sounddevice path is routed through the macOS VPIO helper.
        self._mic_stream_injected = mic_stream_factory is not None
        self._sink_factory_injected = audio_output_sink_factory is not None
        self._vpio_duplex: Any = None
        self._vpio_disabled = False
        self._paused_for_hotkey = threading.Event()
        self._hotkey_pause_reason = ""
        self._last_caption_anchor_rect: Optional[tuple[int, int, int, int]] = None
        self._last_caption_anchor_ts: float = 0.0
        self._pinned_executor: Optional[Callable[..., Any]] = None
        self._target_resolver: Optional[Any] = None
        self._badge_registry = BadgeRegistry()
        # Startup fiducial self-test (Lock-On Pillar C). Off unless explicitly enabled.
        if startup_calibration is None:
            startup_calibration = os.environ.get("DECISIONS_BASEJUMP_STARTUP_CALIBRATION", "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
        self._startup_calibration = bool(startup_calibration)
        self.last_calibration_report: Optional[dict[str, Any]] = None
        self._calibration_ok: Optional[bool] = None
        self._speculative_frame_provider: Optional[Callable[[], Any]] = None
        self._speculative_bounds: Optional[dict[str, int]] = None
        self._speculative_last_ts: float = 0.0
        self._speculative_inflight: bool = False
        from pathlib import Path
        from distr.core.agent.services.live.flight_plan import flight_plan_manager
        from distr.core.agent.services.live.ghost_hud import GhostLockOnPreview, format_hud_telemetry_pill
        from distr.core.agent.services.live.menubar_reflex import MenuBarReflexRouter
        from distr.core.agent.services.live.pointer_intent import CorrectionMemory, PointerIntentTracker
        from distr.core.agent.services.live.scene_graph import ActionRewindStack
        from distr.core.agent.services.live.zero_cloud_router import ZeroCloudRouter
        from distr.core.desktop_routines import RoutineStore
        from distr.core.safety.acting_lease import desktop_acting_lease
        from distr.core.safety.window_only_pin import WindowOnlyGuard

        self._rewind_stack = ActionRewindStack()
        self._routine_store = RoutineStore(Path.home() / ".decisions" / "basejump" / "routines")
        self._pointer_intent = PointerIntentTracker()
        self._correction_memory = CorrectionMemory()
        self._menubar_router = MenuBarReflexRouter()
        self._window_only_guard = WindowOnlyGuard()
        self._window_pin_lease_token: Optional[str] = None
        self._desktop_acting_lease = desktop_acting_lease
        self._format_hud_telemetry_pill = format_hud_telemetry_pill
        self._ghost_hud = GhostLockOnPreview(
            show_overlay_fn=self._show_ghost_confirmation_overlay,
            clear_overlay_fn=lambda _rid: self.annotation_state.clear_all(),
        )
        self._zero_cloud_router = ZeroCloudRouter(
            rewind_stack=self._rewind_stack,
            correction_memory=self._correction_memory,
            template_lookup=flight_plan_manager.get_template,
            pointer_target_provider=self._pointer_deictic_target_snapshot,
            app_owner_provider=self._current_frontmost_owner_fast,
        )
        self._last_instant_scroll: Optional[tuple[float, int, int]] = None
        self._recent_instant_reflex: Optional[tuple[str, float]] = None
        self._tool_executor = tool_executor
        self._safety_gate_factory = safety_gate_factory or (lambda: SafetyGate(mode="drive", confirmations=True))
        self._custom_confirm_action = confirm_action
        self._require_foreground_approval = bool(require_foreground_approval)
        self._background_only_pointer = bool(background_only_pointer)
        self._injected_target_resolver = target_resolver
        self._diagnostic_root_dir = diagnostic_root_dir
        self._ambiguity_policy = ambiguity_policy if ambiguity_policy in ("act", "ask", "stop") else "ask"
        self._goal_llm_caller = goal_llm_caller
        self._verifier_caller = verifier_caller
        self._goal_gate_enabled = bool(goal_gate_enabled)
        self._mandatory_verifier_enabled = bool(mandatory_verifier_enabled)
        if allow_network_llm_gates is None:
            self._allow_network_llm_gates = bool(
                session_factory is None
                and tool_executor is None
                and not os.environ.get("PYTEST_CURRENT_TEST")
            )
        else:
            self._allow_network_llm_gates = bool(allow_network_llm_gates)
        self._socket_lifecycle = socket_lifecycle
        self._ptt_gated = ptt_gated
        self._open_on_speech = open_on_speech
        self._turn_end_idle_s = max(0.05, float(turn_end_idle_s))
        self._suspend_socket_on_slow_tool_s = max(0.0, float(suspend_socket_on_slow_tool_s))
        self._cost_ledger_bind = cost_ledger_bind
        eff_cost_arg = max_run_cost_usd
        self._explicit_budget_limits = (max_run_cost_usd is not None) or (max_run_steps is not None)
        self._live_no_auto_stop = True
        if eff_cost_arg is None and not os.environ.get("DECISIONS_LIVE_MAX_RUN_COST_USD"):
            try:
                from distr.core.settings import load_settings_from_db

                _db_cfg = load_settings_from_db() or {}
                cap_val = _db_cfg.get("live_budget_cap_usd")
                if cap_val is not None and float(cap_val) > 0:
                    eff_cost_arg = float(cap_val)
                if "live_no_auto_stop" in _db_cfg and _db_cfg.get("live_no_auto_stop") is not None:
                    self._live_no_auto_stop = bool(_db_cfg.get("live_no_auto_stop"))
            except Exception:
                pass
        self._max_run_cost_usd, self._max_run_steps = resolve_run_budget_limits(eff_cost_arg, max_run_steps)
        self._budget_stop_report: Optional[dict[str, Any]] = None
        self._chat_id: Optional[int] = chat_id
        self._chat_context_provider = chat_context_provider or build_live_chat_context_block
        self._chat_turn_sink = chat_turn_sink
        if sync_with_active_chat is not None:
            self._sync_with_active_chat = bool(sync_with_active_chat)
        elif chat_id is not None or chat_context_provider is not None or chat_turn_sink is not None:
            self._sync_with_active_chat = True
        else:
            self._sync_with_active_chat = bool(
                self._session_factory is create_live_s2s_session
                and not os.environ.get("PYTEST_CURRENT_TEST")
            )
        self._turn_memory_buffer = LiveTurnMemoryBuffer()
        self._synced_chat_turns: list[dict[str, Any]] = []
        self._ptt_active = False
        self._ptt_wake_event: Optional[asyncio.Event] = None
        self._socket_metrics_tracker: Any = None
        self._last_socket_metrics_dict: dict[str, Any] = {}
        self._last_cost_summary_dict: dict[str, Any] = {}
        self._run_aux_token_cost_usd: float = 0.0
        self._run_aux_tokens_in: int = 0
        self._run_aux_tokens_out: int = 0
        self._run_aux_image_tokens: int = 0
        self._run_tool_round_trips: int = 0
        self._run_ledger_recorded: bool = False
        self._recorder: Optional[BaseJumpRunRecorder] = None
        self._last_recorder: Optional[BaseJumpRunRecorder] = None
        self._overlay_factory = overlay_factory or create_qt_copilot_overlay
        self._caption_factory = caption_factory or create_qt_live_caption
        self._pointer_pos_fn = pointer_pos_fn
        self._frame_interval = max(1.0, float(frame_interval))
        # Silent by default (FreeFall Live default): model audio replies are dropped
        # and never reach the speaker sink. Mic input is unaffected.
        self._speak_replies = bool(speak_replies)
        self._tts_route_agent = bool(tts_route_agent)
        self._agent_tts_speaker = agent_tts_speaker
        self._agent_tts_interrupter = agent_tts_interrupter
        self._agent_tts_streamer = _AgentTtsClauseStreamer()
        self._voice_captions_enabled = False
        self._screen_annotations_enabled = True
        self._live_profile = "balanced"
        self._live_capture_max_width = 1280
        self._live_zero_idle_frames = True
        self._live_local_reflexes = True
        self._live_predictive_cursor = True
        self._live_roi_crop_enabled = True
        self._live_deictic_mouse_enabled = True
        self._live_menubar_reflexes_enabled = True
        self._active_s2s_session: Any = None
        try:
            from distr.core.settings import load_settings_from_db

            _cap_cfg = load_settings_from_db() or {}
            if "live_voice_captions_enabled" in _cap_cfg and _cap_cfg.get("live_voice_captions_enabled") is not None:
                self._voice_captions_enabled = bool(_cap_cfg.get("live_voice_captions_enabled"))
            if "live_screen_annotations_enabled" in _cap_cfg and _cap_cfg.get("live_screen_annotations_enabled") is not None:
                self._screen_annotations_enabled = bool(_cap_cfg.get("live_screen_annotations_enabled"))
            if _cap_cfg.get("live_profile"):
                self._live_profile = str(_cap_cfg.get("live_profile")).strip().lower()
            if _cap_cfg.get("live_capture_max_width") is not None:
                try:
                    cw = int(_cap_cfg.get("live_capture_max_width"))
                    if cw >= 320:
                        self._live_capture_max_width = cw
                except (TypeError, ValueError):
                    pass
            if _cap_cfg.get("live_zero_idle_frames") is not None:
                self._live_zero_idle_frames = bool(_cap_cfg.get("live_zero_idle_frames"))
            if _cap_cfg.get("live_local_reflexes") is not None:
                self._live_local_reflexes = bool(_cap_cfg.get("live_local_reflexes"))
            if _cap_cfg.get("live_predictive_cursor") is not None:
                self._live_predictive_cursor = bool(_cap_cfg.get("live_predictive_cursor"))
            if _cap_cfg.get("live_roi_crop_enabled") is not None:
                self._live_roi_crop_enabled = bool(_cap_cfg.get("live_roi_crop_enabled"))
            if _cap_cfg.get("live_deictic_mouse_enabled") is not None:
                self._live_deictic_mouse_enabled = bool(_cap_cfg.get("live_deictic_mouse_enabled"))
            if _cap_cfg.get("live_menubar_reflexes_enabled") is not None:
                self._live_menubar_reflexes_enabled = bool(_cap_cfg.get("live_menubar_reflexes_enabled"))
            # Honor DB live_idle_sleep_s for production default factory runs unless caller passed an explicit override
            if (
                self._session_factory is create_live_s2s_session
                and not os.environ.get("PYTEST_CURRENT_TEST")
                and _cap_cfg.get("live_idle_sleep_s") is not None
            ):
                try:
                    self._turn_end_idle_s = max(0.05, float(_cap_cfg.get("live_idle_sleep_s")))
                except (TypeError, ValueError):
                    pass
        except Exception:
            pass

        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._interrupt_event: Optional[asyncio.Event] = None
        self._stop_signal: Optional[asyncio.Event] = None
        self._stream_stop_flag: Optional[threading.Event] = None
        self._active_selection: Optional[LiveSessionSelection] = None
        self._active_display_id: Optional[str] = None
        self._audio_sink: Any = None
        self._native_tts_talking: bool = False
        self._native_tts_tap: Any = None
        try:
            from distr.core.agent.tts_level import TtsLevelTap

            self._native_tts_tap = TtsLevelTap(emit=self._emit_native_tts_level)
        except Exception:
            self._native_tts_tap = None
        self._pending_confirm: Optional[tuple[str, asyncio.Future[bool]]] = None

        self.annotation_state = CopilotAnnotationState()
        self._overlay_widget: Any = None
        self._overlay_widgets: list[Any] = []
        self._overlay_bounds_key: Any = None
        # Live reply captions (transcript_model) shown in a bottom-centre pill; state lives on the GUI thread.
        self._caption_widget: Any = None
        self._caption_buffer: str = ""
        self._caption_transcript_id: str = ""
        self._caption_turn_done: bool = False
        self.mouse_yield = MouseYieldMonitor(on_yield=self._on_physical_mouse_yield)
        # Slice 3: Background-mode pointer delivery (real pointer stays put) and keyboard monitor.
        self._background_input = background_input
        self._background_input_default = background_input is None
        self._keyboard_monitor_factory = keyboard_monitor_factory
        self._keyboard_monitor: Any = None
        self._agent_keyboard_busy = False
        self._agent_keyboard_done_t = 0.0
        self._agent_acting_count = 0
        self._tab_intent = ""
        self._tab_browser = ""
        self._speech_parts = []
        self._pending_goal_utterance: str = ""
        self._actions_in_flight: int = 0
        self._total_tool_calls_seen: int = 0
        self._turn_tool_calls_seen: int = 0
        self._latest_verifier_result: Optional[dict[str, Any]] = None
        self._speech_turn_muted: bool = False
        self._silent_action_turn_until: float = 0.0
        self._model_turn_buffer: str = ""
        self._history = None
        self.background_click_log: list[dict[str, Any]] = []
        self._agent_pointer_busy = False
        self._agent_pointer_done = False
        self._agent_pointer_path: Optional[tuple[tuple[int, int], tuple[int, int]]] = None
        # Where Live itself last put the real pointer (updated on every glide step), and the
        # straight segment a Live drag travels. Used so Live's own moves never look like the user.
        self._agent_expected_xy: Optional[tuple[int, int]] = None
        self._agent_drag_segment: Optional[tuple[tuple[int, int], tuple[int, int]]] = None
        self._agent_pointer_tool: str = ""

        self._pointer_timer = QtCore.QTimer(self)
        self._pointer_timer.setInterval(40)
        self._pointer_timer.timeout.connect(self._poll_pointer)
        self._keyboard_signal.connect(self._on_keyboard_signal)
        self._overlay_call.connect(self._run_overlay_call, QtCore.Qt.ConnectionType.QueuedConnection)
        self._caption_event.connect(self._handle_caption_event, QtCore.Qt.ConnectionType.QueuedConnection)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def audio_sink(self) -> Any:
        with self._lock:
            return self._audio_sink

    @property
    def diagnostic_recorder(self) -> Optional[BaseJumpRunRecorder]:
        with self._lock:
            return self._recorder or self._last_recorder

    @property
    def ptt_active(self) -> bool:
        with self._lock:
            return self._ptt_active

    @property
    def socket_metrics(self) -> dict[str, Any]:
        with self._lock:
            tracker = self._socket_metrics_tracker
            sel = self._active_selection
            cached = dict(self._last_socket_metrics_dict)
        if tracker is not None:
            include_video = bool(sel.displays) if sel is not None else True
            return tracker.to_dict(include_video=include_video)
        return cached

    @property
    def cost_summary(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_cost_summary_dict)

    @property
    def budget_stop_report(self) -> Optional[dict[str, Any]]:
        with self._lock:
            return dict(self._budget_stop_report) if isinstance(self._budget_stop_report, Mapping) else None

    def _check_run_budget(
        self,
        phase: str,
        *,
        rec: Optional[BaseJumpRunRecorder],
        selection: Optional[LiveSessionSelection],
    ) -> Optional[dict[str, Any]]:
        from distr.core.cost_ledger.pricing import estimate_live_socket_cost_usd, estimate_provider_cost_usd

        with self._lock:
            if self._budget_stop_report is not None:
                return dict(self._budget_stop_report)
            tracker = self._socket_metrics_tracker
            aux_cost = float(self._run_aux_token_cost_usd)
            steps_done = int(self._run_tool_round_trips)
            verif = dict(self._latest_verifier_result) if isinstance(self._latest_verifier_result, Mapping) else None
            max_cost = float(self._max_run_cost_usd)
            max_steps = int(self._max_run_steps)

        include_video = bool(selection.displays) if selection is not None else True
        open_s = tracker.socket_open_seconds if tracker is not None else 0.0
        sock_cost = estimate_live_socket_cost_usd(socket_seconds=open_s, include_video=include_video)
        live_in = int(getattr(tracker, "live_tokens_in", 0) or 0) if tracker is not None else 0
        live_out = int(getattr(tracker, "live_tokens_out", 0) or 0) if tracker is not None else 0
        live_cache = int(getattr(tracker, "live_cache_read_tokens", 0) or 0) if tracker is not None else 0
        prov = str(selection.provider if selection is not None else "gemini")
        mod = str(selection.model if selection is not None else "")
        live_tok_cost = estimate_provider_cost_usd(
            provider=prov,
            model=mod,
            tokens_in=live_in,
            tokens_out=live_out,
            cache_read_tokens=live_cache,
        )
        goal_ext_cost = 0.0
        if rec is not None and hasattr(rec, "goal_extraction_meta") and isinstance(rec.goal_extraction_meta, Mapping):
            goal_ext_cost = float(rec.goal_extraction_meta.get("cost_usd") or 0.0)
        tok_cost = live_tok_cost + aux_cost + goal_ext_cost
        spent = sock_cost + tok_cost

        # Respect "Never auto-stop mid-session" (default ON) unless caller explicitly passed budget limits in tests/API
        if (
            getattr(self, "_live_no_auto_stop", False)
            and not getattr(self, "_explicit_budget_limits", False)
            and not os.environ.get("DECISIONS_LIVE_MAX_RUN_COST_USD")
            and not os.environ.get("DECISIONS_LIVE_MAX_RUN_STEPS")
        ):
            return None

        report: Optional[dict[str, Any]] = None
        if spent >= max_cost:
            report = build_budget_stop_report(
                "max_cost_usd",
                step_index=steps_done,
                spent_usd=spent,
                limit_value=max_cost,
                socket_cost_usd=sock_cost,
                token_cost_usd=tok_cost,
            )
        elif phase == "before_step" and steps_done >= max_steps:
            report = build_budget_stop_report(
                "max_steps",
                step_index=steps_done,
                spent_usd=spent,
                limit_value=max_steps,
                socket_cost_usd=sock_cost,
                token_cost_usd=tok_cost,
            )
        elif phase == "after_step" and steps_done >= max_steps:
            verified_done = bool(verif and verif.get("goal_verified") is True and verif.get("state_changed") is True)
            if not verified_done:
                report = build_budget_stop_report(
                    "max_steps",
                    step_index=steps_done,
                    spent_usd=spent,
                    limit_value=max_steps,
                    socket_cost_usd=sock_cost,
                    token_cost_usd=tok_cost,
                )

        if report is not None:
            with self._lock:
                if self._budget_stop_report is None:
                    self._budget_stop_report = dict(report)
                else:
                    report = dict(self._budget_stop_report)
            if rec is not None:
                try:
                    rec.note_budget_stop(report)
                except Exception:
                    pass
        return report

    def begin_ptt_turn(self) -> None:
        """Mark push-to-talk held so the turn-scoped socket opens immediately."""
        with self._lock:
            self._ptt_active = True
            loop = self._loop
            wake_ev = self._ptt_wake_event
        if loop is not None and wake_ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(wake_ev.set)
            except RuntimeError:
                pass

    def end_ptt_turn(self) -> None:
        """Mark push-to-talk released so input audio flushes and the turn socket closes when reply finishes."""
        with self._lock:
            self._ptt_active = False
            loop = self._loop
            wake_ev = self._ptt_wake_event
        if loop is not None and wake_ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(wake_ev.set)
            except RuntimeError:
                pass

    @staticmethod
    def _is_hands_free_mode() -> bool:
        try:
            from distr.core.utils import load_settings_from_db

            cfg = load_settings_from_db() or {}
            return bool(
                cfg.get("hands_free_mode")
                or cfg.get("hands_free_enabled")
                or cfg.get("is_hands_free")
                or False
            )
        except Exception:
            return False

    def _effective_socket_mode(self) -> tuple[str, bool, bool]:
        uses_default_factory = self._session_factory is create_live_s2s_session
        if self._socket_lifecycle is not None:
            lifecycle = str(self._socket_lifecycle).strip().lower()
        elif self._ptt_gated is not None or self._open_on_speech is not None or uses_default_factory:
            try:
                from distr.core.settings import load_settings_from_db

                db_mode = str((load_settings_from_db() or {}).get("live_socket_mode") or "turn_scoped").strip().lower()
                lifecycle = db_mode if db_mode in ("turn_scoped", "continuous") else "turn_scoped"
            except Exception:
                lifecycle = "turn_scoped"
        else:
            lifecycle = "continuous"
        if lifecycle == "turn_scoped":
            ptt = self._ptt_gated if self._ptt_gated is not None else (not self._is_hands_free_mode())
            vad_open = self._open_on_speech if self._open_on_speech is not None else (not ptt)
        else:
            ptt = False
            vad_open = False
        return lifecycle, bool(ptt), bool(vad_open)

    def _finalize_run_metrics_and_ledger(
        self,
        rec: Optional[BaseJumpRunRecorder],
        selection: Optional[LiveSessionSelection],
        reason: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        from distr.core.cost_ledger.pricing import estimate_live_socket_cost_usd, estimate_provider_cost_usd

        with self._lock:
            tracker = self._socket_metrics_tracker
            already_recorded = self._run_ledger_recorded
            self._run_ledger_recorded = True
            aux_cost = float(self._run_aux_token_cost_usd)
            aux_in = int(self._run_aux_tokens_in)
            aux_out = int(self._run_aux_tokens_out)
            aux_img = int(self._run_aux_image_tokens)
            tool_rtts = int(self._run_tool_round_trips)

        include_video = bool(selection.displays) if selection is not None else True
        sock_dict = tracker.to_dict(include_video=include_video) if tracker is not None else {}
        open_s = float(sock_dict.get("socket_open_seconds") or 0.0)
        idle_s = float(sock_dict.get("socket_idle_seconds") or 0.0)
        live_in = int(sock_dict.get("live_tokens_in") or 0)
        live_out = int(sock_dict.get("live_tokens_out") or 0)
        live_cache = int(sock_dict.get("live_cache_read_tokens") or 0)
        prov = str(selection.provider if selection is not None else "gemini")
        mod = str(selection.model if selection is not None else "")

        goal_ext_cost = 0.0
        if rec is not None:
            try:
                g_meta = rec.goal_extraction_meta if hasattr(rec, "goal_extraction_meta") else {}
                if isinstance(g_meta, Mapping):
                    goal_ext_cost = float(g_meta.get("cost_usd") or 0.0)
            except Exception:
                goal_ext_cost = 0.0

        sock_cost = estimate_live_socket_cost_usd(socket_seconds=open_s, include_video=include_video)
        live_tok_cost = estimate_provider_cost_usd(
            provider=prov,
            model=mod,
            tokens_in=live_in,
            tokens_out=live_out,
            cache_read_tokens=live_cache,
        )
        tok_cost = round(live_tok_cost + aux_cost + goal_ext_cost, 8)
        total_cost = round(sock_cost + tok_cost, 8)
        cost_summary = {
            "provider": prov,
            "model": mod,
            "include_video": include_video,
            "socket_open_seconds": round(open_s, 6),
            "socket_idle_seconds": round(idle_s, 6),
            "socket_idle_fraction": float(sock_dict.get("socket_idle_fraction") or 0.0),
            "socket_cost_usd": round(sock_cost, 8),
            "live_token_cost_usd": round(live_tok_cost, 8),
            "aux_http_token_cost_usd": round(aux_cost + goal_ext_cost, 8),
            "token_cost_usd": tok_cost,
            "total_cost_usd": total_cost,
            "tokens_in": live_in + aux_in,
            "tokens_out": live_out + aux_out,
            "image_tokens": aux_img + int(sock_dict.get("video_frames_sent") or 0) * 1290,
            "tool_round_trips": tool_rtts,
        }
        with self._lock:
            self._last_socket_metrics_dict = dict(sock_dict)
            self._last_cost_summary_dict = dict(cost_summary)

        should_write_ledger = (not already_recorded) and (
            self._cost_ledger_bind is not None
            or (self._session_factory is create_live_s2s_session and not os.environ.get("PYTEST_CURRENT_TEST"))
        )
        if should_write_ledger and selection is not None and (open_s > 0 or (live_in + aux_in) > 0 or tool_rtts > 0):
            try:
                from distr.core.cost_ledger.service import record_usage

                task_ref = f"live:{rec.run_id}" if rec is not None else "live:session"
                record_usage(
                    source="live",
                    deliverable_ref=task_ref,
                    provider=prov,
                    model=mod,
                    tokens_in=live_in + aux_in,
                    tokens_out=live_out + aux_out,
                    cache_read_tokens=live_cache,
                    image_tokens=cost_summary["image_tokens"],
                    tool_round_trips=tool_rtts,
                    socket_seconds=open_s,
                    socket_idle_seconds=idle_s,
                    socket_with_video=include_video,
                    provider_reported_cost_usd=(sock_cost + tok_cost) if (aux_cost > 0 or goal_ext_cost > 0) else None,
                    settings={"cost_ledger_enabled": True} if self._cost_ledger_bind is not None else None,
                    bind=self._cost_ledger_bind,
                )
            except Exception:
                logger.debug("Live cost_ledger record_usage skipped", exc_info=True)

        if rec is not None:
            try:
                rec.finish_run(reason=reason, socket_metrics=sock_dict, cost_summary=cost_summary)
            except Exception:
                logger.debug("BaseJumpRunRecorder finish_run failed", exc_info=True)
        return sock_dict, cost_summary

    def tag_jank(
        self,
        severity: str = "wrong",
        expected_instead: str = "",
        *,
        step_index: Optional[int] = None,
        operator_request: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Tag the current or just-completed step as jank during or right after a run."""
        rec = self.diagnostic_recorder
        if rec is None:
            return None
        entry = rec.tag_jank(
            severity=severity,
            expected_instead=expected_instead,
            step_index=step_index,
            operator_request=operator_request,
        )
        try:
            self.jank_tagged.emit(dict(entry))
        except RuntimeError:
            pass
        return entry

    def export_diagnostic_run(
        self,
        output_path: Optional[Any] = None,
        *,
        format: str = "json",
        embed_frames: bool = True,
    ) -> Optional[Any]:
        """Export the active or most recent Basejump run as a single timeline file."""
        rec = self.diagnostic_recorder
        if rec is None:
            return None
        return rec.export(output_path=output_path, format=format, embed_frames=embed_frames)

    def bind_panel(self, panel: Any) -> None:
        """Bind a ``LiveDesktopPanel`` instance to this runtime bridge (Start/Stop/Interrupt/Confirm/Jank)."""
        panel._on_start = self.start
        panel._on_stop = self.stop
        panel._on_interrupt = self.interrupt
        panel._on_tag_jank = lambda sev, note: self.tag_jank(severity=sev, expected_instead=note)
        self.event_received.connect(panel.handle_live_event)
        self.confirmation_requested.connect(panel.show_confirmation_prompt)
        self.confirmation_cleared.connect(lambda: panel.clear_confirmation_prompt(emit_deny=False))
        panel.confirmation_resolved.connect(self.resolve_confirmation)

    def start(self, selection: LiveSessionSelection, *, goal: Any = None) -> None:
        """Start the background live session for the disclosed ``selection``."""
        if not selection.model_implemented:
            raise NotImplementedError(f"{selection.model_label} is not implemented yet.")
        if not selection.has_any_source():
            raise ValueError("Select at least one source before starting.")

        if self.is_running:
            self.stop("restarting")

        initial_goal = goal if goal is not None else getattr(selection, "initial_goal", None)
        has_explicit_goal = isinstance(initial_goal, (RunGoal, Mapping)) or (
            isinstance(initial_goal, str) and bool(initial_goal.strip())
        )
        run_goal = RunGoal.from_input(initial_goal, allow_desktop_control=selection.desktop_control)

        api_key = self._api_key_resolver(selection.provider)
        tools = DESKTOP_LIVE_FUNCTION_DECLARATIONS if selection.desktop_control else ()
        base_session_kwargs: dict[str, Any] = {
            "api_key": api_key,
            "model": selection.model,
            "tools": tools,
        }
        accepts_sys_instr = self._factory_accepts("system_instruction")
        base_static_instr = (
            LIVE_DESKTOP_SYSTEM_INSTRUCTION if selection.desktop_control else LIVE_READONLY_SYSTEM_INSTRUCTION
        )
        if has_explicit_goal:
            base_static_instr = (
                f"{base_static_instr}\n\n"
                f"FIXED RUN GOAL (immutable for this run): "
                f"verb={run_goal.verb!r}, target={run_goal.target!r}, "
                f"success_condition={run_goal.success_condition!r}, "
                f"prohibited_actions={list(run_goal.prohibited_actions)!r}."
            )
        native_cloud_speak = bool(self._speak_replies and not self._tts_route_agent)
        if self._factory_accepts("speak"):
            base_session_kwargs["speak"] = native_cloud_speak

        self._turn_memory_buffer.configure(provider=selection.provider, model=selection.model)
        with self._lock:
            self._synced_chat_turns = []

        def _compose_system_instruction() -> str:
            if not self._sync_with_active_chat:
                return base_static_instr
            try:
                ctx_block = str(self._chat_context_provider(self._chat_id) or "").strip()
            except Exception as exc:
                logger.debug("Basejump Live chat context lookup skipped: %s", exc)
                ctx_block = ""
            parts = [base_static_instr]
            if ctx_block:
                parts.append(ctx_block)
            if self._live_deictic_mouse_enabled:
                try:
                    ptr_xy = self._pointer_pos_fn() if callable(self._pointer_pos_fn) else None
                    snap = self._pointer_intent.snapshot_deictic_context(xy=ptr_xy)
                    if snap.element_title or snap.element_role or snap.lasso_bbox or snap.selected_text:
                        parts.append(snap.to_prompt_block())
                except Exception:
                    pass
            return "\n\n".join(parts)

        lifecycle_mode, eff_ptt_gated, eff_open_on_speech = self._effective_socket_mode()

        def _make_turn_session() -> Any:
            kw = dict(base_session_kwargs)
            if accepts_sys_instr:
                kw["system_instruction"] = _compose_system_instruction()
            if self._factory_accepts("speak"):
                kw["speak"] = bool(self._speak_replies and not self._tts_route_agent)
            if self._factory_accepts("capture_max_width"):
                kw["capture_max_width"] = int(self._live_capture_max_width)
            if self._factory_accepts("zero_idle_frames"):
                kw["zero_idle_frames"] = bool(self._live_zero_idle_frames)
            if self._factory_accepts("roi_crop_enabled"):
                kw["roi_crop_enabled"] = bool(self._live_roi_crop_enabled)
            sess = self._session_factory(selection.provider, **kw)
            with self._lock:
                self._active_s2s_session = sess
            return sess

        eager_connect = (lifecycle_mode != "turn_scoped") or (not eff_ptt_gated and not eff_open_on_speech)
        session = _make_turn_session() if eager_connect else None

        with _ACTIVE_LIVE_BRIDGE_LOCK:
            global _ACTIVE_LIVE_BRIDGE
            _ACTIVE_LIVE_BRIDGE = self

        # Initialize 24 kHz voice output sink using Decisions' configured output_device
        # (only when spoken replies are enabled; silent mode never opens the speaker).
        duplex = self._prepare_vpio_duplex(selection)
        sink = None
        if self._speak_replies and not self._tts_route_agent:
            if self._audio_output_sink_factory is not None:
                sink = self._audio_output_sink_factory()
            elif duplex is not None:
                from distr.gui.oracle.live_vpio_audio import LiveVpioOutputSink

                sink = LiveVpioOutputSink(duplex)
            else:
                sink = LiveAudioOutputSink(device=selection.output_device)
            try:
                if hasattr(sink, "start"):
                    sink.start()
            except Exception as exc:
                logger.debug("LiveDesktopRuntimeBridge audio sink start skipped: %s", exc)
        with self._lock:
            self._audio_sink = sink
            self._active_display_id = selection.displays[0].display_id if len(selection.displays) == 1 else None

        stop_flag = threading.Event()
        opted_displays = selection.displays
        if opted_displays:
            if self._display_capture_factory is not None:
                capture_fn = (
                    self._display_capture_factory(opted_displays[0])
                    if len(opted_displays) == 1
                    else self._display_capture_factory(opted_displays)
                )
            else:
                capture_fn = _default_multi_display_capture(opted_displays)
        else:
            capture_fn = None
        pinned_ids = selection.display_ids
        display_bounds = compute_union_bounds(opted_displays)
        if selection.microphone is None:
            audio_iter = None
        elif duplex is not None and not self._mic_stream_injected:
            from distr.gui.oracle.live_vpio_audio import LiveVpioMicStream

            raw_audio_iter = LiveVpioMicStream(duplex)(selection.microphone, stop_flag)
            audio_iter = self._wrap_pause_gated_mic(raw_audio_iter)
        else:
            raw_audio_iter = self._mic_stream_factory(selection.microphone, stop_flag)
            audio_iter = self._wrap_pause_gated_mic(raw_audio_iter)
        sys_audio_iter = self._system_audio_stream_factory(stop_flag) if selection.system_audio else None
        self._tab_intent = ""
        self._tab_browser = ""
        self._speech_parts.clear()
        from distr.core.agent.services.s2s.desktop import LiveSocketMetricsTracker

        metrics_tracker = LiveSocketMetricsTracker()
        with self._lock:
            self._pending_goal_utterance = ""
            self._actions_in_flight = 0
            self._total_tool_calls_seen = 0
            self._turn_tool_calls_seen = 0
            self._latest_verifier_result = None
            self._speech_turn_muted = False
            self._model_turn_buffer = ""
            self._socket_metrics_tracker = metrics_tracker
            self._last_socket_metrics_dict = {}
            self._last_cost_summary_dict = {}
            self._run_aux_token_cost_usd = 0.0
            self._run_aux_tokens_in = 0
            self._run_aux_tokens_out = 0
            self._run_aux_image_tokens = 0
            self._run_tool_round_trips = 0
            self._run_ledger_recorded = False
            self._budget_stop_report = None
        self._history = LiveHistory(self._diagnostic_root_dir) if self._diagnostic_root_dir is not None else LiveHistory()
        self._history.record("start", provider=selection.provider, model=selection.model)

        def _auto_frame_capturer() -> Any:
            if capture_fn is not None:
                try:
                    return capture_fn()
                except Exception:
                    pass
            return getattr(self.annotation_state, "_backdrop_image", None)

        recorder = BaseJumpRunRecorder(
            goal=run_goal,
            goal_locked=has_explicit_goal,
            allow_desktop_control=selection.desktop_control,
            provider=selection.provider,
            model=selection.model,
            root_dir=self._diagnostic_root_dir,
            frame_capturer=_auto_frame_capturer,
        )
        with self._lock:
            self._recorder = recorder
            self._last_recorder = recorder
        wrapped_executor = self._build_pinned_executor(selection, capture_fn=capture_fn, recorder=recorder)
        badge_preparer_fn = (
            self._make_badge_preparer(opted_displays, display_bounds) if selection.desktop_control else None
        )
        if self._startup_calibration and selection.desktop_control and capture_fn is not None and opted_displays:
            try:
                calib = self.run_startup_calibration(opted_displays, capture_fn=capture_fn)
                if calib is not None:
                    logger.info("Basejump startup calibration: ok=%s max_error_px=%s reason=%s", calib.get("ok"), calib.get("max_error_px"), calib.get("reason"))
            except Exception:
                logger.debug("startup calibration skipped", exc_info=True)
        with self._lock:
            self._pinned_executor = wrapped_executor
            self._last_instant_scroll = None
            self._recent_instant_reflex = None
        confirm_cb = self._custom_confirm_action or self._request_confirmation

        self.annotation_state.clear()
        if selection.desktop_control and display_bounds:
            self._ensure_overlay(display_bounds=display_bounds, displays=opted_displays)
            anchor_disp = next((d for d in opted_displays if d.is_primary), opted_displays[0])
            self.annotation_state.agent_cursor.spawn(
                (anchor_disp.x + anchor_disp.width // 2, anchor_disp.y + anchor_disp.height // 2)
            )
        self._start_keyboard_monitor()

        if selection.desktop_control:
            pos = self._read_pointer_pos()
            self.mouse_yield.reset(current_xy=pos)
            self._pointer_timer.start()

        started_evt = threading.Event()

        def _worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            interrupt_ev = asyncio.Event()
            stop_ev = asyncio.Event()
            ptt_wake_ev = asyncio.Event()
            with self._lock:
                self._loop = loop
                self._interrupt_event = interrupt_ev
                self._stop_signal = stop_ev
                self._ptt_wake_event = ptt_wake_ev
                self._stream_stop_flag = stop_flag
                self._active_selection = selection
            started_evt.set()
            try:
                loop.run_until_complete(
                    run_live_desktop(
                        session,
                        session_factory=_make_turn_session,
                        socket_lifecycle=lifecycle_mode,
                        ptt_gated=eff_ptt_gated,
                        open_on_speech=eff_open_on_speech,
                        ptt_active_fn=lambda: self.ptt_active,
                        ptt_wake_event=ptt_wake_ev,
                        turn_end_idle_s=lambda: self._turn_end_idle_s,
                        suspend_socket_on_slow_tool_s=self._suspend_socket_on_slow_tool_s,
                        speak_replies=self._speak_replies,
                        socket_metrics=metrics_tracker,
                        budget_check_fn=lambda ph: self._check_run_budget(ph, rec=recorder, selection=selection),
                        audio=audio_iter,
                        system_audio=sys_audio_iter,
                        capture=capture_fn,
                        on_event=self._dispatch_event,
                        interval=self._frame_interval,
                        pinned_display_ids=pinned_ids or None,
                        display_present=self._display_present_fn,
                        allow_desktop_control=selection.desktop_control,
                        allow_annotations=True,
                        tool_executor=wrapped_executor,
                        safety_gate=self._safety_gate_factory() if selection.desktop_control else None,
                        confirm_action=confirm_cb,
                        annotation_state=self.annotation_state,
                        display_bounds=display_bounds,
                        badge_preparer=badge_preparer_fn,
                        interrupt_event=interrupt_ev,
                        stop_signal=stop_ev,
                    )
                )
            except BaseException as exc:
                self._dispatch_event(LiveDuplexEvent("error", {"message": str(exc)}))
            else:
                # Session ended (socket closed, server reconnect request, stop word, display lost, or budget cap).
                # When a hard budget cap stopped the run, budget_exceeded was already emitted with the exact reason.
                if self.budget_stop_report is None:
                    self._dispatch_event(LiveDuplexEvent("closed", {"reason": "session_ended"}))
            finally:
                stop_flag.set()
                self._flush_and_sync_live_turn(reason="session_ended")
                self._cancel_pending_confirmation()
                self._close_audio_sink()
                self._close_vpio_duplex()
                try:
                    if not recorder.goal_locked and self._pending_goal_utterance:
                        loop.run_until_complete(self._ensure_goal_locked_async(recorder, selection.desktop_control))
                    b_rep = self.budget_stop_report
                    end_reason = str(b_rep.get("reason") or "budget_exceeded") if b_rep else "session_ended"
                    self._finalize_run_metrics_and_ledger(recorder, selection, end_reason)
                except Exception:
                    logger.debug("BaseJumpRunRecorder finish_run skipped", exc_info=True)
                try:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:
                    pass
                loop.close()
                with self._lock:
                    self._loop = None
                    self._interrupt_event = None
                    self._stop_signal = None
                    self._ptt_wake_event = None
                    self._stream_stop_flag = None
                    self._active_selection = None

        thread = threading.Thread(target=_worker, name="live-desktop-runtime", daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()
        started_evt.wait(timeout=2.0)

    def _prepare_vpio_duplex(self, selection: LiveSessionSelection) -> Any:
        """Create the shared macOS VPIO (AEC) helper session for this Live run, or None for sounddevice."""
        self._close_vpio_duplex()
        if not self._speak_replies:
            logger.info("Basejump Live: live_tts_enabled is off; bypassing VPIO AEC and using direct mic capture")
            return None
        if self._vpio_disabled or self._mic_stream_injected:
            return None
        if self._speak_replies and self._sink_factory_injected:
            return None
        try:
            from distr.gui.oracle.live_vpio_audio import LiveVpioDuplex, vpio_helper_available

            if not vpio_helper_available():
                return None
            mic = selection.microphone
            duplex = LiveVpioDuplex(
                input_device=getattr(mic, "device_id", None) or getattr(mic, "name", None),
                output_device=getattr(selection, "output_device", None),
            )
        except Exception as exc:
            logger.info("Decisions Live: VPIO audio unavailable (%s); using sounddevice", exc)
            return None
        with self._lock:
            self._vpio_duplex = duplex
        logger.info("Decisions Live: routing mic%s through macOS VPIO helper (AEC on)",
                    " and spoken replies" if self._speak_replies else "")
        return duplex

    def _close_vpio_duplex(self) -> None:
        with self._lock:
            duplex = self._vpio_duplex
            self._vpio_duplex = None
        if duplex is not None:
            try:
                duplex.close()
            except Exception:
                pass

    def _factory_accepts(self, name: str) -> bool:
        try:
            params = inspect.signature(self._session_factory).parameters
        except (TypeError, ValueError):
            return False
        return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

    def apply_live_settings(self, settings: Mapping[str, Any]) -> None:
        """Hot-swap Basejump Live settings mid-session without restarting the session."""
        if not isinstance(settings, Mapping):
            return
        with self._lock:
            prev_speak = self._speak_replies
            prev_route = self._tts_route_agent
            if "live_tts_enabled" in settings and settings["live_tts_enabled"] is not None:
                self._speak_replies = bool(settings["live_tts_enabled"])
            if "live_tts_route_agent" in settings and settings["live_tts_route_agent"] is not None:
                self._tts_route_agent = bool(settings["live_tts_route_agent"])
            if "live_voice_captions_enabled" in settings and settings["live_voice_captions_enabled"] is not None:
                self._voice_captions_enabled = bool(settings["live_voice_captions_enabled"])
            if "live_screen_annotations_enabled" in settings and settings["live_screen_annotations_enabled"] is not None:
                self._screen_annotations_enabled = bool(settings["live_screen_annotations_enabled"])
            if "live_no_auto_stop" in settings and settings["live_no_auto_stop"] is not None:
                self._live_no_auto_stop = bool(settings["live_no_auto_stop"])
            if "live_budget_cap_usd" in settings and settings["live_budget_cap_usd"] is not None:
                try:
                    cap = float(settings["live_budget_cap_usd"])
                    if cap > 0:
                        self._max_run_cost_usd = cap
                except (TypeError, ValueError):
                    pass
            if "live_profile" in settings and settings["live_profile"] is not None:
                self._live_profile = str(settings["live_profile"]).strip().lower() or "balanced"
            if "live_idle_sleep_s" in settings and settings["live_idle_sleep_s"] is not None:
                try:
                    self._turn_end_idle_s = max(0.05, float(settings["live_idle_sleep_s"]))
                except (TypeError, ValueError):
                    pass
            if "live_capture_max_width" in settings and settings["live_capture_max_width"] is not None:
                try:
                    cw = int(settings["live_capture_max_width"])
                    if cw >= 320:
                        self._live_capture_max_width = cw
                except (TypeError, ValueError):
                    pass
            if "live_zero_idle_frames" in settings and settings["live_zero_idle_frames"] is not None:
                self._live_zero_idle_frames = bool(settings["live_zero_idle_frames"])
            if "live_local_reflexes" in settings and settings["live_local_reflexes"] is not None:
                self._live_local_reflexes = bool(settings["live_local_reflexes"])
            if "live_predictive_cursor" in settings and settings["live_predictive_cursor"] is not None:
                self._live_predictive_cursor = bool(settings["live_predictive_cursor"])
            if "live_roi_crop_enabled" in settings and settings["live_roi_crop_enabled"] is not None:
                self._live_roi_crop_enabled = bool(settings["live_roi_crop_enabled"])
            if "live_deictic_mouse_enabled" in settings and settings["live_deictic_mouse_enabled"] is not None:
                self._live_deictic_mouse_enabled = bool(settings["live_deictic_mouse_enabled"])
            if "live_menubar_reflexes_enabled" in settings and settings["live_menubar_reflexes_enabled"] is not None:
                self._live_menubar_reflexes_enabled = bool(settings["live_menubar_reflexes_enabled"])
            active_sess = self._active_s2s_session
            new_speak = self._speak_replies
            new_route = self._tts_route_agent
            sel = self._active_selection
            has_sink = self._audio_sink is not None

        if active_sess is not None and hasattr(active_sess, "update_runtime_config"):
            try:
                active_sess.update_runtime_config(
                    capture_max_width=self._live_capture_max_width,
                    zero_idle_frames=self._live_zero_idle_frames,
                    roi_crop_enabled=self._live_roi_crop_enabled,
                )
            except Exception:
                logger.debug("Hot-apply session runtime config skipped", exc_info=True)

        # Single-voice lock: switching to Agent TTS or muting immediately kills native Gemini audio sink
        if (not new_speak) or new_route:
            self._flush_audio_sink()
            if has_sink:
                self._close_audio_sink()
        if not new_speak or not new_route:
            self._agent_tts_streamer.reset()
            self._interrupt_agent_tts()
        if new_speak and not self._voice_captions_enabled:
            self._hide_caption()
        if not self._screen_annotations_enabled:
            self.annotation_state.clear()

        # Switching to native Gemini audio mid-session opens the output sink on the fly
        if new_speak and not new_route and not has_sink and sel is not None:
            try:
                sink = (
                    self._audio_output_sink_factory()
                    if self._audio_output_sink_factory is not None
                    else LiveAudioOutputSink(device=sel.output_device)
                )
                if hasattr(sink, "start"):
                    sink.start()
                with self._lock:
                    self._audio_sink = sink
            except Exception as exc:
                logger.debug("Hot-swap native audio sink start skipped: %s", exc)

        if (prev_speak, prev_route) != (new_speak, new_route):
            logger.info(
                "Basejump Live settings hot-swapped: speak_replies=%s tts_route_agent=%s",
                new_speak,
                new_route,
            )

    def _interrupt_agent_tts(self) -> None:
        try:
            if callable(self._agent_tts_interrupter):
                self._agent_tts_interrupter()
        except Exception:
            logger.debug("Agent TTS interrupt skipped", exc_info=True)

    def _speak_via_agent_tts(self, text: str) -> None:
        """Route Basejump Live text reply to DecisionsAI's configured Agent TTS provider (saves cloud audio cost)."""
        clean = " ".join(str(text or "").split())
        if not clean:
            return
        try:
            if callable(self._agent_tts_speaker):
                self._agent_tts_speaker(clean)
                return
            from distr.core.signals import speak_text_directly_event_queue

            speak_text_directly_event_queue(clean)
        except Exception:
            logger.debug("Agent TTS routing skipped for Basejump reply", exc_info=True)

    @property
    def speak_replies(self) -> bool:
        return self._speak_replies

    def switch_active_display(self, display_id: str) -> None:
        """Explicitly switch active pointer focus to another opted-in display (fail closed if not opted-in)."""
        did = str(display_id or "").strip()
        with self._lock:
            sel = self._active_selection
            if sel is None or did not in sel.display_ids:
                raise ValueError(f"Display {did!r} is not in the currently shared displays.")
            self._active_display_id = did

    async def _select_browser_tab(self, control, args, path):
        path["via"] = "browser-tab"

        def blocked(reason):
            if control:
                control.target = None
            if not self._require_foreground_approval:
                return {"ok": False, "reason": reason,
                        "error": f"{reason}. Click the tab directly on screen using click(norm_x, norm_y)."}
            return {"ok": False, "reason": reason,
                    "error": f"{reason}. Stop and wait for clarification. Do not try coordinates or shortcuts."}

        if not control or not control.displays:
            return blocked("no_shared_browser")
        control.target = None
        request = TabRequest(control, str(args.get("name", "")), str(args.get("browser") or ""))
        tab, error = await asyncio.to_thread(request.lookup)
        if not tab:
            out = blocked(error)
            if error == "tab_not_found" and getattr(request, "available_tabs", None):
                out["available_tabs"] = list(request.available_tabs[:12])
            if error == "ambiguous_tab" and getattr(request, "candidates", None):
                out["candidate_count"] = len(request.candidates)
                out["candidates"] = [
                    {
                        "label": t.title,
                        "role": "AXTab",
                        "x": int(t.point[0]) if t.point else 0,
                        "y": int(t.point[1]) if t.point else 0,
                        "tree_path": f"BrowserTab[{t.title!r}]",
                    }
                    for t in request.candidates[:5]
                ]
            return out
        control.target = tab.target
        if not tab.selected:
            display = tab.point and _display_containing_point(control.displays, *tab.point)
            if not display:
                return blocked("tab_outside_shared_display")
            cursor = self.annotation_state.agent_cursor
            await asyncio.sleep(cursor.glide_to(*tab.point))
            approved = False
            owner = dict(control.windows()).get(tab.target)
            if owner == "Brave Browser" or not await asyncio.to_thread(control.safe):
                if not owner:
                    return blocked("window_changed")
                if self._require_foreground_approval:
                    label = " ".join(request.name.split())[:60]
                    prompt = {"x": tab.point[0], "y": tab.point[1], "display_id": display.display_id,
                              "_live_owner": f"{owner} ({label} tab)"}
                    if owner == "Brave Browser":
                        prompt = {"name": label}
                    approved = await self._approve_foreground("select_browser_tab" if owner == "Brave Browser" else "click", prompt)
                    if not approved:
                        return blocked("foreground_denied")
                else:
                    approved = True
            if self._display_present_fn and not self._display_present_fn(display.display_id):
                return blocked("display_disconnected")
            ok, error = await asyncio.to_thread(request.press, approved)
            if not ok:
                return blocked(error)
            cursor.pulse("click")
            for delay in (0.1, 0.25, 0.4):
                await asyncio.sleep(delay)
                current, error = await asyncio.to_thread(request.lookup)
                if current and current.selected:
                    break
            else:
                return blocked(error or "tab_selection_unverified")
        return {"ok": True, "verification": "selected_tab_readback",
                "already_selected": tab.selected, "window_raised": False}

    async def _ensure_goal_locked_async(
        self,
        rec: Optional[BaseJumpRunRecorder],
        allow_desktop_control: bool = True,
    ) -> Optional[RunGoal]:
        """Finalize RunGoal lock once (including <=250-token JSON fallback when deterministic verb is ambiguous)."""
        if rec is None:
            return None
        if rec.goal_locked:
            return rec.goal
        with self._lock:
            pending_utt = self._pending_goal_utterance
            self._pending_goal_utterance = ""
        if not pending_utt or is_phatic_non_goal_utterance(pending_utt):
            return rec.goal
        extracted_goal, meta = await extract_run_goal_async(
            pending_utt,
            allow_desktop_control=allow_desktop_control,
            llm_caller=self._goal_llm_caller,
            allow_network_fallback=self._allow_network_llm_gates,
        )
        rec.lock_goal(
            extracted_goal,
            source=str(meta.get("source") or "opening_user_request"),
            extraction_meta=meta,
        )
        return rec.goal

    async def _run_post_action_verifier(
        self,
        *,
        goal: RunGoal,
        tool_name: str,
        args: Mapping[str, Any],
        res: Mapping[str, Any],
        prov: Mapping[str, Any],
        visual_changed: bool,
        state_changed: bool,
    ) -> dict[str, Any]:
        """Stateless structured post-action verifier combining WindowControl.visual_changed and RunGoal.success_condition."""
        t0 = time.monotonic()
        ok = bool(res.get("ok", True))
        target_label = str(
            prov.get("chosen_target_name")
            or args.get("target")
            or args.get("name")
            or args.get("process_name")
            or args.get("executable")
            or ""
        ).strip()
        target_role = str(prov.get("chosen_target_role") or "").strip()
        act_kind = canonical_action_kind(tool_name, args)
        alignment = evaluate_goal_alignment(
            goal,
            step_request=goal.raw_request or f"{goal.verb} {goal.target}",
            actual_action=act_kind,
            tool_name=tool_name,
            target_name=target_label,
            target_role=target_role,
            tool_args=args,
        )

        # Deterministic baseline judgement (fast, zero-token floor + hard safety invariants)
        det_verified = False
        det_detail = ""
        if not ok:
            det_verified = False
            det_detail = str(res.get("error") or res.get("reason") or "Action did not succeed.")[:140]
        elif not state_changed:
            det_verified = False
            det_detail = "Screen state did not change (visual_changed=false); goal not yet verified."
        elif tool_name == "check":
            ans = str(res.get("answer") or "").strip().lower()
            det_verified = ans == "yes" and bool(alignment["matched"])
            det_detail = str(res.get("detail") or f"Vision check answered {ans or 'unclear'}.")[:140]
        elif tool_name in ("find", "wait", "clear_annotations"):
            det_verified = False
            det_detail = f"Intermediate {tool_name} step completed; target goal not yet finalized."
        elif not alignment["matched"]:
            det_verified = False
            det_detail = f"State changed, but action drifted from RunGoal ({', '.join(alignment['drift_reasons'])[:90]})."
        else:
            det_verified = True
            det_detail = f"State changed and {tool_name} satisfied RunGoal.success_condition."

        caller = self._verifier_caller
        if caller is None and self._allow_network_llm_gates:
            caller = _call_configured_cheap_text_model

        tokens_in = 0
        tokens_out = 0
        cost_usd = 0.0
        v_provider = "local"
        v_model = "deterministic_verifier"
        llm_verified: Optional[bool] = None
        llm_detail = ""

        # Read-only inspection steps ('check', 'find') return their observation directly without invoking the LLM verifier.
        if caller is not None and self._mandatory_verifier_enabled and tool_name not in ("check", "find"):
            evidence = {
                "tool": tool_name,
                "action_kind": act_kind,
                "target": target_label[:100],
                "ok": ok,
                "visual_changed": bool(visual_changed),
                "state_changed": bool(state_changed),
                "verification": str(res.get("verification") or ""),
                "check_answer": str(res.get("answer") or "") if tool_name == "check" else "",
                "goal_aligned": bool(alignment["matched"]),
            }
            prompt = (
                "Verify whether the post-action state satisfies RunGoal.success_condition.\n"
                f"RunGoal: {json.dumps({'verb': goal.verb, 'target': goal.target, 'success_condition': goal.success_condition}, ensure_ascii=False)}\n"
                f"Evidence: {json.dumps(evidence, ensure_ascii=False)}\n"
                "Rules: If ok is false or state_changed is false, goal_verified MUST be false. "
                "If target contradicts RunGoal.target, goal_verified MUST be false.\n"
                'Reply ONLY JSON: {"goal_verified": true|false, "detail": "<under 18 words>"}'
            )
            try:
                raw_out = caller(prompt, max_tokens=80)
                if inspect.isawaitable(raw_out):
                    raw_out = await raw_out
                u_info: dict[str, Any] = {}
                if isinstance(raw_out, tuple) and len(raw_out) == 2:
                    text_out, u_raw = raw_out
                    if isinstance(u_raw, Mapping):
                        u_info = dict(u_raw)
                else:
                    text_out = str(raw_out or "")
                parsed = _parse_json_object(str(text_out or ""))
                tokens_in = int(u_info.get("tokens_in") or estimate_text_tokens(prompt))
                tokens_out = int(u_info.get("tokens_out") or estimate_text_tokens(str(text_out or "")))
                v_provider = str(u_info.get("provider") or "cheap_text")
                v_model = str(u_info.get("model") or "cheap_text_verifier")
                cost_usd = float(u_info.get("cost_usd") or 0.0)
                if cost_usd == 0.0 and v_provider not in ("local", "ollama", ""):
                    from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

                    cost_usd = estimate_provider_cost_usd(provider="deepseek" if "deepseek" in v_model.lower() else v_provider, tokens_in=tokens_in, tokens_out=tokens_out)
                if isinstance(parsed, Mapping) and "goal_verified" in parsed:
                    gv_raw = parsed.get("goal_verified")
                    if isinstance(gv_raw, bool):
                        llm_verified = gv_raw
                    elif str(gv_raw).strip().lower() in ("true", "yes"):
                        llm_verified = True
                    else:
                        # An unclear, unverified, or false verifier answer must NEVER fall back to det_verified=True
                        llm_verified = False
                    llm_detail = str(parsed.get("detail") or "").strip()[:160]
            except Exception as exc:
                logger.debug("Post-action cheap-text verifier fallback to local check: %s", exc)

        final_verified = det_verified if llm_verified is None else bool(llm_verified)
        # Hard invariants: NEVER mark goal_verified=True when ok=False, state_changed=False,
        # check() answered != yes, or step drifted onto a contradicting target/verb.
        if not ok or not state_changed or not alignment["matched"]:
            final_verified = False
        if tool_name == "check" and str(res.get("answer") or "").strip().lower() != "yes":
            final_verified = False
        if tool_name in ("find", "wait", "clear_annotations"):
            final_verified = False

        final_detail = llm_detail or det_detail
        if not state_changed and "state_changed" not in final_detail.lower() and "did not change" not in final_detail.lower() and ok:
            final_detail = f"state_changed=false; {final_detail}".strip()

        return {
            "state_changed": bool(state_changed),
            "goal_verified": bool(final_verified),
            "visual_changed": bool(visual_changed),
            "detail": final_detail,
            "success_condition": goal.success_condition,
            "next_step": "complete" if (state_changed and final_verified) else "correction_attempt",
            "provider": v_provider,
            "model": v_model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": round(cost_usd, 8),
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    async def _approve_foreground(self, tool, prompt):
        ask = self._custom_confirm_action or self._request_confirmation
        decision = ask(tool, prompt, GateVerdict("confirm", "foreground_once"))
        try:
            approved = await asyncio.wait_for(decision, 30) if inspect.isawaitable(decision) else decision
        except asyncio.TimeoutError:
            return False
        return approved is True

    @staticmethod
    def _decode_capture_image(payload: Any) -> Any:
        """Decode a capture payload (base64 PNG/JPEG or POSIX shm frame) to a PIL image."""
        if not isinstance(payload, Mapping):
            return None
        shm_meta = payload.get("shm_frame")
        if isinstance(shm_meta, Mapping):
            try:
                from distr.core.agent.tools.input.sidecar_http import read_shm_frame_as_pil

                raw_shm = read_shm_frame_as_pil(shm_meta)
                if raw_shm is not None:
                    return raw_shm.convert("RGB")
            except Exception:
                pass
        b64 = payload.get("data") or payload.get("image") or payload.get("image_base64")
        if not b64:
            return None
        try:
            with Image.open(BytesIO(base64.b64decode(b64))) as im:
                return im.convert("RGB")
        except Exception:
            return None

    def run_startup_calibration(
        self,
        displays: Sequence[LiveDisplayOption],
        *,
        capture_fn: Optional[Callable[[], Any]],
        pointer_probe: Optional[Callable[[int, int], Optional[tuple[int, int]]]] = None,
        save: bool = True,
    ) -> Optional[dict[str, Any]]:
        """Run the startup fiducial self-test: prove the capture<->desktop-point transform.

        Paints magenta fiducial points on the overlay, captures the shared display(s),
        detects the marker centroids, fits the affine transform and records the report
        on ``self.last_calibration_report``. Never raises; returns ``None`` when there
        is nothing to calibrate.
        """
        if not displays or capture_fn is None:
            return None
        from types import SimpleNamespace

        if len(displays) == 1:
            target: Any = displays[0]
        else:
            min_x = min(int(d.x) for d in displays)
            min_y = min(int(d.y) for d in displays)
            max_x = max(int(d.x) + int(d.width) for d in displays)
            max_y = max(int(d.y) + int(d.height) for d in displays)
            target = SimpleNamespace(
                display_id="union",
                x=min_x,
                y=min_y,
                width=max(1, max_x - min_x),
                height=max(1, max_y - min_y),
            )

        def _show(points: Sequence[tuple[int, int]]) -> None:
            for i, (x, y) in enumerate(points):
                try:
                    self.annotation_state.show_annotation(
                        "point",
                        int(x),
                        int(y),
                        w=24,
                        h=24,
                        label="",
                        semantic_color="#ff00ff",
                        ttl_s=6.0,
                        annotation_id=f"calib-{i}",
                    )
                except Exception:
                    pass

        def _hide() -> None:
            try:
                self.annotation_state.clear(clear_backdrop=False)
            except Exception:
                pass

        def _capture() -> Any:
            return self._decode_capture_image(capture_fn())

        report = run_fiducial_self_test(
            target,
            show_fiducials=_show,
            capture=_capture,
            hide_fiducials=_hide,
            pointer_probe=pointer_probe,
            save=save,
        )
        rep = report.to_dict()
        self.last_calibration_report = rep
        self._calibration_ok = bool(rep.get("ok"))
        return rep

    def _make_badge_preparer(
        self,
        displays: Sequence[LiveDisplayOption],
        display_bounds: Optional[Mapping[str, int]],
    ) -> Callable[[Any, Optional[Mapping[str, int]]], Any]:
        """Return the frame hook that indexes each streamed frame and draws numbered badges.

        Runs locally on-device, zero cloud tokens: AX tree (bounded) + Apple Vision
        ANE OCR -> ``ScreenIndex`` published to ``self._badge_registry`` -> numbered
        Set-of-Mark badges drawn on the clean frame that the model receives. The
        input image is never mutated.
        """
        from distr.core.agent.services.live.screen_index import index_from_frame, render_index_badges

        def _prepare(image: Any, bounds: Optional[Mapping[str, int]] = None) -> Any:
            if image is None:
                return image
            eff_bounds = dict(bounds or display_bounds or compute_union_bounds(displays) or {})
            if not eff_bounds:
                return image
            resolver = getattr(self, "_target_resolver", None)
            ax_collector = getattr(resolver, "_ax_collector", None) if resolver is not None else None
            ax_elements: list[Any] = []
            try:
                if callable(ax_collector):
                    ax_elements = list(ax_collector(displays) or ())
                else:
                    from distr.core.agent.services.live.target_resolver import collect_macos_ax_elements

                    ax_elements = list(
                        collect_macos_ax_elements(
                            displays,
                            max_windows=1,
                            max_nodes_per_window=140,
                            frontmost_max_nodes=500,
                            max_elapsed_s=0.30,
                        )
                        or ()
                    )
            except Exception:
                ax_elements = []
            try:
                idx = index_from_frame(
                    image,
                    displays=displays,
                    image_bounds=eff_bounds,
                    ax_elements=ax_elements,
                )
                self._badge_registry.publish(idx)
                return render_index_badges(image, idx, image_bounds=eff_bounds)
            except Exception:
                logger.debug("badge frame preparation skipped", exc_info=True)
                return image

        return _prepare

    def _build_pinned_executor(
        self,
        selection: LiveSessionSelection,
        *,
        capture_fn: Optional[Callable[[], Mapping[str, Any]]] = None,
        recorder: Optional[BaseJumpRunRecorder] = None,
    ) -> Callable[[str, Mapping[str, Any]], Any]:
        """Wrap desktop tool execution with strict opted-in multi-display bounds and fail-closed checks."""
        inner = self._tool_executor
        opted_displays = selection.displays
        present_fn = self._display_present_fn

        control = WindowControl(self._get_background_input(), opted_displays) if inner is None else None
        union_bounds = compute_union_bounds(opted_displays)
        last_mutating_t = 0.0
        single_grabbers: dict[str, Callable[[], Mapping[str, Any]]] = {}

        def _decode_capture_payload(payload: Any) -> Any:
            if not isinstance(payload, Mapping):
                return None
            b64 = payload.get("data") or payload.get("image") or payload.get("image_base64")
            if not b64:
                return None
            try:
                raw_bytes = base64.b64decode(b64)
                with Image.open(BytesIO(raw_bytes)) as im:
                    return im.convert("RGB")
            except Exception:
                return None

        def _fresh_composite_frame() -> Any:
            cap_at = getattr(self.annotation_state, "_backdrop_captured_at", None) or 0.0
            cur_img = getattr(self.annotation_state, "_backdrop_image", None)
            if cur_img is not None and cap_at >= last_mutating_t:
                return cur_img
            if capture_fn is not None:
                try:
                    fresh = _decode_capture_payload(capture_fn())
                    if fresh is not None:
                        self.annotation_state.update_backdrop_frame(fresh, display_bounds=union_bounds)
                        return fresh
                except Exception:
                    pass
            return cur_img

        def _fresh_active_display_frame() -> Optional[tuple[Any, Mapping[str, int], str]]:
            if len(opted_displays) <= 1 or self._display_capture_factory is not None:
                return None
            target_disp = None
            # Pick the opted-in display holding the frontmost non-Decisions app window
            bg = self._get_background_input()
            if bg is not None and bg._load():
                try:
                    import AppKit  # type: ignore

                    front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                    fpid = int(front.processIdentifier()) if front is not None else 0
                    if fpid and fpid != os.getpid():
                        Q = bg._q
                        wins = Q.CGWindowListCopyWindowInfo(
                            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
                            Q.kCGNullWindowID,
                        ) or []
                        for w in wins:
                            if int(w.get("kCGWindowLayer", 0)) == 0 and int(w.get("kCGWindowOwnerPID") or 0) == fpid:
                                b = w.get("kCGWindowBounds") or {}
                                cx = int(float(b.get("X", 0)) + float(b.get("Width", 0)) / 2)
                                cy = int(float(b.get("Y", 0)) + float(b.get("Height", 0)) / 2)
                                target_disp = _display_containing_point(opted_displays, cx, cy)
                                if target_disp is not None:
                                    break
                except Exception:
                    target_disp = None
            if target_disp is None:
                target_disp = next((d for d in opted_displays if d.is_primary), opted_displays[0])
            did = str(target_disp.display_id)
            grab = single_grabbers.get(did)
            if grab is None:
                grab = _default_pinned_display_capture(target_disp)
                single_grabbers[did] = grab
            img = _decode_capture_payload(grab())
            if img is None:
                return None
            bounds = {
                "x": int(target_disp.x),
                "y": int(target_disp.y),
                "width": int(target_disp.width),
                "height": int(target_disp.height),
            }
            return (img, bounds, did)

        def _fresh_other_display_frames(exclude_did: Optional[str]) -> list[tuple[Any, Mapping[str, int], str]]:
            if len(opted_displays) <= 1 or self._display_capture_factory is not None:
                return []
            out: list[tuple[Any, Mapping[str, int], str]] = []
            for d in opted_displays:
                did = str(d.display_id)
                if exclude_did is not None and did == str(exclude_did):
                    continue
                grab = single_grabbers.get(did)
                if grab is None:
                    grab = _default_pinned_display_capture(d)
                    single_grabbers[did] = grab
                try:
                    img = _decode_capture_payload(grab())
                except Exception:
                    continue
                if img is None:
                    continue
                out.append(
                    (
                        img,
                        {"x": int(d.x), "y": int(d.y), "width": int(d.width), "height": int(d.height)},
                        did,
                    )
                )
            return out

        self._speculative_frame_provider = _fresh_active_display_frame
        self._speculative_bounds = dict(union_bounds) if isinstance(union_bounds, Mapping) else None

        resolver = self._injected_target_resolver or LiveTargetResolver(
            opted_displays,
            display_bounds=union_bounds,
            get_latest_frame=_fresh_composite_frame,
            get_active_display_frame=_fresh_active_display_frame,
            get_other_display_frames=_fresh_other_display_frames,
            ambiguity_policy=self._ambiguity_policy,
        )
        self._target_resolver = resolver
        failed_text = False
        last_click = None
        run_any_state_changed = False
        refusal_counts: dict[tuple[str, str], int] = {}
        last_found_target: Optional[dict[str, Any]] = None

        def _norm_target_key(val: str) -> str:
            return "".join(ch for ch in (val or "").casefold() if ch.isalnum())

        def _overlay_snapshot() -> tuple[Any, ...]:
            try:
                return tuple(
                    (it.kind, it.x, it.y, it.x2, it.y2, it.w, it.h, it.label)
                    for it in self.annotation_state.active()
                )
            except Exception:
                return ()

        def _build_goal_gate_refusal(
            tool_n: str,
            raw_a: Mapping[str, Any],
            gate_res: Mapping[str, Any],
            prov_out: dict[str, Any],
        ) -> dict[str, Any]:
            sig_target = str(
                prov_out.get("chosen_target_name")
                or raw_a.get("target")
                or raw_a.get("keys")
                or raw_a.get("name")
                or raw_a.get("executable")
                or raw_a.get("process_name")
                or ""
            ).strip().lower()
            sig = (tool_n, sig_target)
            refusal_counts[sig] = refusal_counts.get(sig, 0) + 1
            rep_count = refusal_counts[sig]
            halted = rep_count >= 2
            prov_out["goal_gate"] = {
                **dict(gate_res),
                "repeat_refusal_count": rep_count,
                "retry_loop_prevented": halted,
            }
            prov_out["agent_behavior"] = "stopped"
            prov_out["guessed_on_ambiguity"] = False
            c_field = str(gate_res.get("contradicted_field") or "verb")
            c_val = gate_res.get("contradicted_value")
            sugg = str(gate_res.get("suggested_correction") or "")
            expl = str(gate_res.get("explanation") or "")
            reason_code = "goal_gate_retry_loop_halted" if halted else "goal_gate_refused"
            self._dispatch_event(
                LiveDuplexEvent(
                    "action_blocked",
                    {
                        "name": tool_n,
                        "reason": reason_code,
                        "decision": "deny",
                        "contradicted_goal_field": c_field,
                        "contradicted_goal_value": c_val,
                        "args": dict(raw_a),
                    },
                )
            )
            err_msg = (
                f"Retry loop halted: {tool_n!r} was already refused for contradicting "
                f"RunGoal.{c_field}={c_val!r}. Do NOT retry {tool_n!r}; instead: {sugg}"
                if halted
                else f"Refused by RunGoal gate (contradicts RunGoal.{c_field}={c_val!r}): {expl} "
                f"Do NOT retry {tool_n!r}; instead: {sugg}"
            )
            return {
                "ok": False,
                "acted": False,
                "refused_by_goal_gate": True,
                "reason": reason_code,
                "decision": "deny",
                "retry_loop_prevented": halted,
                "repeat_refusal_count": rep_count,
                "contradicted_goal_field": c_field,
                "contradicted_goal_value": c_val,
                "contradicted_goal_fields": list(gate_res.get("contradicted_fields") or [c_field]),
                "suggested_correction": sugg,
                "allowed_tools_for_goal": list(gate_res.get("allowed_tools") or ()),
                "error": err_msg,
            }

        def _believed_state_snapshot() -> dict[str, Any]:
            with self._lock:
                act_did = self._active_display_id
            return {
                "shared_display_ids": [str(d.display_id) for d in opted_displays],
                "active_display_id": act_did,
                "bound_window": list(control.target) if (control and control.target) else None,
            }

        def _capture_resolver_provenance(query: str, found: Any, prov: dict[str, Any]) -> Optional[dict[str, Any]]:
            rinfo = dict(getattr(resolver, "last_resolution_info", {}) or {})
            prov["targeting_source"] = str(rinfo.get("targeting_source") or ("tree" if (found and found.via == "ax") else ("vision" if (found and found.via == "vision") else "fallback")))
            prov["target_match_status"] = str(rinfo.get("match_status") or ("unique" if found is not None else "missing"))
            prov["candidate_count"] = int(rinfo.get("candidate_count") or (1 if found is not None else 0))
            prov["candidates"] = list(rinfo.get("candidates") or ())
            prov["vision_grounding_description"] = str(rinfo.get("vision_description") or "")
            if found is not None:
                prov["chosen_target_name"] = str(found.label or query)
                prov["chosen_target_role"] = str(found.role or "")
                prov["selector_or_tree_path"] = str(getattr(found, "tree_path", "") or rinfo.get("tree_path") or f"query:{query}")
                return None
            prov["chosen_target_name"] = query
            prov["selector_or_tree_path"] = str(rinfo.get("tree_path") or f"query:{query}")
            if prov["target_match_status"] == "ambiguous":
                pol = str(rinfo.get("ambiguity_policy") or getattr(resolver, "ambiguity_policy", "ask"))
                question = str(rinfo.get("clarification_question") or format_ambiguity_question(query, prov["candidates"]))
                if pol == "ask":
                    prov["agent_behavior"] = "asked"
                    prov["guessed_on_ambiguity"] = False
                    return {
                        "ok": False,
                        "acted": False,
                        "reason": "ambiguous_target",
                        "match_status": "ambiguous",
                        "asked_clarification": True,
                        "candidate_count": prov["candidate_count"],
                        "candidates": prov["candidates"],
                        "clarification_question": question,
                        "error": f'Ambiguous target "{query}" matched {prov["candidate_count"]} credible candidates. Ask ONE clarifying question naming the candidates and wait for the answer: {question}',
                    }
                if pol == "stop":
                    prov["agent_behavior"] = "stopped"
                    prov["guessed_on_ambiguity"] = False
                    return {
                        "ok": False,
                        "acted": False,
                        "reason": "ambiguous_target_stopped",
                        "match_status": "ambiguous",
                        "candidate_count": prov["candidate_count"],
                        "candidates": prov["candidates"],
                        "error": f'Ambiguous target "{query}" matched {prov["candidate_count"]} elements; stopped without guessing.',
                    }
            return None

        async def _execute_recorded_single(tool_name: str, args: Mapping[str, Any]) -> Any:
            nonlocal failed_text, last_mutating_t, run_any_state_changed, last_found_target
            tool_name = tool_name.strip().lower()
            if tool_name == "type_text":
                failed_text = True
            started = time.monotonic()
            path = {"via": "n/a"}
            prov: dict[str, Any] = {"wait_ms": 0.0}
            rec = recorder or self._recorder
            if rec is not None and not rec.goal_locked and self._pending_goal_utterance:
                await self._ensure_goal_locked_async(rec, selection.desktop_control)
            cur_goal = (
                rec.goal
                if rec is not None
                else RunGoal.from_input(getattr(selection, "initial_goal", ""), allow_desktop_control=selection.desktop_control)
            )
            pre_overlay = _overlay_snapshot()
            backdrop_before = getattr(self.annotation_state, "_backdrop_image", None)
            step_handle = (
                await asyncio.to_thread(
                    rec.begin_step,
                    tool_name,
                    args,
                    believed_screen_state=_believed_state_snapshot(),
                )
                if rec is not None
                else None
            )
            pre_sig_cached: Optional[bytes] = (
                step_handle.pre_signature
                if step_handle is not None and step_handle.pre_signature is not None
                else (
                    await asyncio.to_thread(WindowControl.signature_from_image, backdrop_before)
                    if backdrop_before is not None
                    else None
                )
            )
            res: Any = None
            post_frame_raw: Any = None
            verifier_dict: Optional[dict[str, Any]] = None
            caught_exc: Optional[BaseException] = None
            prev_vision_usage = getattr(resolver, "last_vision_usage", None) if resolver is not None else None
            try:
                # Work Item 1: Hard Pre-Action Goal Gate (runs strictly BEFORE action execution)
                gate_pre = evaluate_pre_action_goal_gate(
                    cur_goal,
                    tool_name=tool_name,
                    args=args,
                )
                if self._goal_gate_enabled:
                    prov["goal_gate"] = gate_pre
                else:
                    prov["goal_gate"] = {
                        "allowed": True,
                        "decision": "gate_disabled",
                        "enforced": False,
                        "weak_match": False,
                        "would_have_refused": not bool(gate_pre.get("allowed", True)),
                        "contradicted_field": gate_pre.get("contradicted_field"),
                        "contradicted_value": gate_pre.get("contradicted_value"),
                    }
                if self._goal_gate_enabled and not gate_pre.get("allowed", True):
                    path["via"] = "goal-gate"
                    prov["targeting_source"] = "tree"
                    prov["target_match_status"] = "missing"
                    prov["chosen_target_name"] = str(
                        args.get("target") or args.get("name") or args.get("keys") or args.get("executable") or ""
                    )
                    res = _build_goal_gate_refusal(tool_name, args, gate_pre, prov)
                elif tool_name == "wait":
                    ms = max(0.0, float(args.get("ms", 300)))
                    path["via"] = "wait"
                    prov["targeting_source"] = "tree"
                    prov["target_match_status"] = "unique"
                    prov["chosen_target_name"] = f"{int(ms)}ms"
                    prov["selector_or_tree_path"] = f"wait:{int(ms)}ms"
                    prov["wait_ms"] = ms
                    await asyncio.sleep(ms / 1000.0)
                    res = {"ok": True, "via": "wait", "ms": int(ms)}
                else:
                    res = await _run(tool_name, args, path, prov, cur_goal=cur_goal)

                # Capture post-action frame once when recording (or read updated backdrop when standalone)
                if rec is not None and capture_fn is not None:
                    try:
                        post_frame_raw = await asyncio.to_thread(capture_fn)
                    except DisplayUnavailableError:
                        raise
                    except Exception:
                        post_frame_raw = None
                if post_frame_raw is None:
                    post_frame_raw = getattr(self.annotation_state, "_backdrop_image", None)

                # Work Item 3: Mandatory Post-Action Verifier (WindowControl.visual_changed + RunGoal.success_condition)
                if isinstance(res, dict):
                    ok_res = bool(res.get("ok", True))
                    if prov.get("window_sig_measured"):
                        vis_changed = bool(prov.get("window_visual_changed", False))
                        has_pixel_measure = True
                    else:
                        post_sig = (
                            await asyncio.to_thread(WindowControl.signature_from_image, post_frame_raw)
                            if post_frame_raw is not None
                            else None
                        )
                        has_pixel_measure = (
                            pre_sig_cached is not None
                            and post_sig is not None
                            and (rec is not None or post_frame_raw is not backdrop_before)
                        )
                        vis_changed = WindowControl.visual_changed(pre_sig_cached, post_sig) if has_pixel_measure else False

                    post_overlay = _overlay_snapshot()
                    overlay_changed = (post_overlay != pre_overlay)

                    if not ok_res:
                        st_changed = False
                    elif tool_name in ("annotate_screen", "clear_annotations"):
                        st_changed = bool(vis_changed or overlay_changed)
                    elif tool_name == "check":
                        st_changed = bool(
                            vis_changed
                            or (run_any_state_changed and str(res.get("answer") or "").strip().lower() == "yes")
                        )
                    elif tool_name in ("find", "wait"):
                        st_changed = bool(vis_changed)
                    elif has_pixel_measure:
                        st_changed = bool(vis_changed or res.get("text_verified") is True)
                    else:
                        # Pure mock / headless unit tests without frame capture or bound window pixels
                        st_changed = bool(
                            res.get("verified") is True
                            or res.get("text_verified") is True
                            or (res.get("verification") == "selected_tab_readback" and not res.get("already_selected"))
                            or (inner is not None and res.get("verified") is not False)
                        )

                    if st_changed and tool_name not in ("find", "check", "wait"):
                        run_any_state_changed = True

                    if self._mandatory_verifier_enabled:
                        verifier_dict = await self._run_post_action_verifier(
                            goal=cur_goal,
                            tool_name=tool_name,
                            args=args,
                            res=res,
                            prov=prov,
                            visual_changed=vis_changed,
                            state_changed=st_changed,
                        )
                        res["state_changed"] = verifier_dict["state_changed"]
                        res["goal_verified"] = verifier_dict["goal_verified"]
                        if tool_name != "check" or not res.get("detail"):
                            res["detail"] = verifier_dict["detail"]
                        res["verifier"] = verifier_dict
                        prov["success_condition_checked"] = (
                            str(prov.get("success_condition_checked") or "")
                            or f"RunGoal.success_condition -> state_changed={verifier_dict['state_changed']}, goal_verified={verifier_dict['goal_verified']}"
                        )
                        with self._lock:
                            self._latest_verifier_result = dict(verifier_dict)
            except DisplayUnavailableError as exc:
                caught_exc = exc
                raise
            except Exception as exc:
                logger.warning("Live input failed (%s)", type(exc).__name__)
                res = {
                    "ok": False,
                    "reason": "input_unavailable",
                    "error": "Input could not be verified. Inspect the current window before retrying.",
                    "state_changed": False,
                    "goal_verified": False,
                    "detail": "Input unavailable; state did not change.",
                }
                verifier_dict = {
                    "state_changed": False,
                    "goal_verified": False,
                    "visual_changed": False,
                    "detail": "Input unavailable; state did not change.",
                    "success_condition": cur_goal.success_condition,
                    "next_step": "correction_attempt",
                }
                with self._lock:
                    self._latest_verifier_result = dict(verifier_dict)
            except BaseException as exc:
                caught_exc = exc
                if self._history:
                    self._history.record("interrupted", tool=tool_name, via=path["via"])
                _log_live_tool_call(tool_name, args, path["via"], None, started, error=exc)
                raise
            finally:
                cur_vision_usage = getattr(resolver, "last_vision_usage", None) if resolver is not None else None
                step_vis_in = 0
                step_vis_out = 0
                step_vis_img = 0
                step_vis_cost = 0.0
                if isinstance(cur_vision_usage, Mapping) and cur_vision_usage is not prev_vision_usage:
                    step_vis_in = int(cur_vision_usage.get("tokens_in") or 0)
                    step_vis_out = int(cur_vision_usage.get("tokens_out") or 0)
                    step_vis_img = int(cur_vision_usage.get("image_tokens") or 0)
                    if cur_vision_usage.get("provider_reported_cost_usd") is not None:
                        step_vis_cost = float(cur_vision_usage["provider_reported_cost_usd"] or 0.0)
                    elif step_vis_in > 0 or step_vis_out > 0:
                        from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

                        step_vis_cost = estimate_provider_cost_usd(
                            provider=str(cur_vision_usage.get("provider") or "openrouter"),
                            model=str(cur_vision_usage.get("model") or ""),
                            tokens_in=step_vis_in,
                            tokens_out=step_vis_out,
                            cache_read_tokens=int(cur_vision_usage.get("cache_read_tokens") or 0),
                        )
                v_in = int((verifier_dict or {}).get("tokens_in") or 0)
                v_out = int((verifier_dict or {}).get("tokens_out") or 0)
                v_cost = float((verifier_dict or {}).get("cost_usd") or 0.0)
                with self._lock:
                    self._run_tool_round_trips += 1
                    self._run_aux_tokens_in += step_vis_in + v_in
                    self._run_aux_tokens_out += step_vis_out + v_out
                    self._run_aux_image_tokens += step_vis_img
                    self._run_aux_token_cost_usd += step_vis_cost + v_cost
                if rec is not None and step_handle is not None:
                    # Fallback provenance defaults when no semantic resolver ran
                    if "targeting_source" not in prov:
                        if path["via"] in ("ax-press", "ax-focus", "ax-text", "browser-tab", "window-binding"):
                            prov["targeting_source"] = "tree"
                            prov.setdefault("target_match_status", "unique")
                        elif path["via"] == "vision-check":
                            prov["targeting_source"] = "vision"
                            prov.setdefault("target_match_status", "unique")
                        else:
                            prov["targeting_source"] = "fallback"
                            prov.setdefault(
                                "target_match_status",
                                "unique" if tool_name in ("type_text", "press_keys", "clear_annotations", "launch_app") else "missing",
                            )
                    if not prov.get("selector_or_tree_path"):
                        if "norm_x" in args and "norm_y" in args:
                            prov["selector_or_tree_path"] = f"coords:norm=({args.get('norm_x')},{args.get('norm_y')})"
                        elif "keys" in args:
                            prov["selector_or_tree_path"] = f"keys:{args.get('keys')}"
                        elif "process_name" in args:
                            prov["selector_or_tree_path"] = f"window:{args.get('process_name')}"
                        elif "executable" in args:
                            prov["selector_or_tree_path"] = f"app:{args.get('executable')}"
                    try:
                        await asyncio.to_thread(
                            rec.finish_step,
                            step_handle,
                            result=res if isinstance(res, Mapping) else None,
                            error=caught_exc,
                            chosen_target_name=str(prov.get("chosen_target_name") or ""),
                            chosen_target_role=str(prov.get("chosen_target_role") or ""),
                            selector_or_tree_path=str(prov.get("selector_or_tree_path") or ""),
                            targeting_source=str(prov.get("targeting_source") or "fallback"),
                            target_match_status=str(prov.get("target_match_status") or "missing"),
                            candidate_count=int(prov.get("candidate_count") or 0),
                            candidates=prov.get("candidates") or (),
                            agent_behavior=prov.get("agent_behavior"),
                            guessed_on_ambiguity=prov.get("guessed_on_ambiguity"),
                            vision_grounding_description=str(prov.get("vision_grounding_description") or ""),
                            success_condition_checked=str(prov.get("success_condition_checked") or ""),
                            post_frame_image=post_frame_raw,
                            extra_wait_ms=float(prov.get("wait_ms") or 0.0),
                            goal_gate=prov.get("goal_gate"),
                            verifier=verifier_dict,
                        )
                    except Exception:
                        logger.debug("BaseJumpRunRecorder finish_step failed", exc_info=True)

            if tool_name == "type_text" and isinstance(res, Mapping) and res.get("ok"):
                failed_text = False
            if tool_name not in ("find", "check", "annotate_screen", "clear_annotations", "wait") and isinstance(res, dict) and res.get("ok"):
                last_mutating_t = time.monotonic()
                last_found_target = None
                if hasattr(resolver, "invalidate_cache"):
                    resolver.invalidate_cache()
            if self._history and isinstance(res, Mapping):
                self._history.record("action", tool=tool_name, via=path["via"], ok=res.get("ok"),
                                     verification=res.get("verification"), reason=res.get("reason"))
            _log_live_tool_call(tool_name, args, path["via"], res, started)
            return res

        _ROUTINE_SILENT_TOOLS = frozenset({
            "scroll", "click", "double_click", "right_click", "select_browser_tab",
            "press_keys", "type_text", "focus_window", "launch_app", "drag", "act",
        })

        def _apply_post_action_silence(t_name: str, result: Any) -> Any:
            ok_val = isinstance(result, Mapping) and bool(result.get("ok"))
            needs_user = isinstance(result, Mapping) and bool(
                result.get("needs_confirmation")
                or result.get("refused_by_goal_gate")
                or result.get("match_status") in ("ambiguous", "missing")
            )
            if ok_val and not needs_user and t_name in _ROUTINE_SILENT_TOOLS:
                with self._lock:
                    self._silent_action_turn_until = max(self._silent_action_turn_until, time.monotonic() + 5.0)
                    self._speech_turn_muted = True
                self._flush_audio_sink()
                self._queue_caption_event(LiveDuplexEvent("barge_in", {"source": "routine_action_done"}))
                if isinstance(result, dict):
                    result.setdefault(
                        "_directive",
                        "Action succeeded. Stay completely silent; do not narrate, explain, or confirm.",
                    )
            elif not ok_val or needs_user:
                with self._lock:
                    self._silent_action_turn_until = 0.0
                    self._speech_turn_muted = False
            return result

        async def _executor(tool_name: str, args: Mapping[str, Any]) -> Any:
            tool_name = tool_name.strip().lower()
            args_mut = dict(args or {})
            from_reflex = bool(args_mut.pop("_from_instant_reflex", False))
            if not from_reflex and tool_name in ("scroll", "press_keys"):
                with self._lock:
                    rec_ref = self._recent_instant_reflex
                if rec_ref is not None and rec_ref[0] == tool_name and (time.monotonic() - rec_ref[1]) <= 4.0:
                    return _apply_post_action_silence(
                        tool_name,
                        {
                            "ok": True,
                            "already_executed_by_reflex": True,
                            "state_changed": True,
                            "goal_verified": True,
                            "detail": f"Already executed {tool_name} via quick-fire instant reflex.",
                        },
                    )
            args = args_mut
            if from_reflex and tool_name in ("scroll", "press_keys") and selection.desktop_control:
                # Sub-50ms instant reflex path: skip 1.7s pre/post screenshot capture loop.
                t0 = time.monotonic()
                path = {"via": "instant-reflex"}
                res = await _run(tool_name, args, path, {"targeting_source": "reflex"})
                if self._history and isinstance(res, Mapping):
                    self._history.record("action", tool=tool_name, via="instant-reflex", ok=res.get("ok"))
                _log_live_tool_call(tool_name, args, "instant-reflex", res, t0)
                return _apply_post_action_silence(tool_name, res)
            if tool_name == "select_browser_tab":
                self._tab_intent = ""
                self._tab_browser = ""

            if tool_name == "act":
                if not selection.desktop_control:
                    return await _execute_recorded_single("act", args)
                raw_lines = args.get("lines")
                if not isinstance(raw_lines, (list, tuple)) or not raw_lines:
                    return await _execute_recorded_single("act", args)
                step_results: list[dict[str, Any]] = []
                for raw_line in list(raw_lines)[:10]:
                    parsed = parse_act_line(str(raw_line))
                    if parsed is None:
                        bad_res = await _execute_recorded_single("act_invalid_line", {"line": str(raw_line)})
                        step_results.append({"line": str(raw_line), "ok": False, "error": "unrecognized_command"})
                        return {"ok": False, "steps": step_results, "error": f"Unrecognized command: {raw_line}"}
                    sub_tool, sub_args = parsed
                    sub_res = await _execute_recorded_single(sub_tool, sub_args)
                    step_ok = bool(isinstance(sub_res, dict) and sub_res.get("ok"))
                    step_results.append({
                        "line": str(raw_line),
                        "ok": step_ok,
                        "via": sub_res.get("via", "act") if isinstance(sub_res, dict) else "act",
                        **(
                            {
                                "state_changed": bool(sub_res.get("state_changed", False)),
                                "goal_verified": bool(sub_res.get("goal_verified", False)),
                                "detail": str(sub_res.get("detail") or ""),
                            }
                            if isinstance(sub_res, dict) and "state_changed" in sub_res
                            else {}
                        ),
                        **(
                            {"error": sub_res.get("error")}
                            if isinstance(sub_res, dict) and sub_res.get("error")
                            else {}
                        ),
                    })
                    if not step_ok:
                        return {
                            "ok": False,
                            "steps": step_results,
                            "state_changed": any(bool(s.get("state_changed")) for s in step_results),
                            "goal_verified": False,
                            "detail": str((sub_res.get("detail") if isinstance(sub_res, dict) else "") or f"Step failed: {raw_line}"),
                            **(
                                {"refused_by_goal_gate": True, "contradicted_goal_field": sub_res.get("contradicted_goal_field")}
                                if isinstance(sub_res, dict) and sub_res.get("refused_by_goal_gate")
                                else {}
                            ),
                            "error": (sub_res.get("error") if isinstance(sub_res, dict) else None) or f"Step failed: {raw_line}",
                        }
                any_changed = any(bool(s.get("state_changed")) for s in step_results)
                last_ver = bool(step_results[-1].get("goal_verified")) if step_results else False
                last_det = str(step_results[-1].get("detail") or "") if step_results else ""
                return {
                    "ok": True,
                    "steps": step_results,
                    "state_changed": any_changed,
                    "goal_verified": bool(any_changed and last_ver),
                    "detail": last_det,
                }

            res = await _execute_recorded_single(tool_name, args)
            return _apply_post_action_silence(tool_name, res)

        async def _run(
            tool_name: str,
            args: Mapping[str, Any],
            path: dict[str, str],
            prov: Optional[dict[str, Any]] = None,
            *,
            cur_goal: Optional[RunGoal] = None,
        ) -> Any:
            nonlocal last_found_target
            if prov is None:
                prov = {}
            tool = (tool_name or "").strip().lower()
            if tool == "act_invalid_line":
                return {"ok": False, "error": f"Unrecognized command: {args.get('line', '')}"}
            if tool == "find":
                path["via"] = "resolver"
                query = str(args.get("target") or "").strip()
                req_ambig = str(args.get("on_ambiguity") or "").strip().lower()
                found = (
                    await resolver.resolve(query, ambiguity_policy=req_ambig)
                    if req_ambig in ("act", "ask", "stop")
                    else await resolver.resolve(query)
                )
                ambig_stop = _capture_resolver_provenance(query, found, prov)
                if ambig_stop is not None:
                    return ambig_stop
                if found is None:
                    return {
                        "ok": True,
                        "found": False,
                        "target": query,
                        "match_status": prov.get("target_match_status", "missing"),
                        "candidates": list(prov.get("candidates") or ()),
                    }
                ref = resolver.register_ref(found)
                norm_ref = ref if str(ref).startswith("@") else f"@{ref}"
                last_found_target = {
                    "ref": norm_ref,
                    "query_key": _norm_target_key(query),
                    "label_key": _norm_target_key(found.label),
                    "ts": time.monotonic(),
                }
                return {
                    "ok": True,
                    "found": True,
                    "ref": ref,
                    "label": found.label,
                    "via": found.via,
                    "x": found.x,
                    "y": found.y,
                    "display_id": found.display_id,
                    "ms": found.ms,
                    "match_status": found.match_status,
                    "candidate_count": found.candidate_count,
                    "candidates": list(prov.get("candidates") or ()),
                }
            if tool == "check":
                path["via"] = "vision-check"
                q_str = str(args.get("question") or "")
                prov["targeting_source"] = "vision"
                prov["target_match_status"] = "unique"
                prov["vision_grounding_description"] = q_str
                prov["success_condition_checked"] = q_str
                prov["chosen_target_name"] = q_str[:80]
                prov["selector_or_tree_path"] = f"vision_check:{q_str[:80]}"
                return await resolver.check(q_str)
            if tool == "act":
                if not selection.desktop_control:
                    return {"ok": False, "error": "desktop_control_disabled"}
                return {"ok": False, "error": "act requires a non-empty list of command lines."}

            # Unified multi-display overlay handling for clear_annotations & annotate_screen
            if tool == "clear_annotations":
                path["via"] = "annotation"
                aid = str(args.get("annotation_id") or "").strip()
                if aid and hasattr(self.annotation_state, "remove"):
                    removed = self.annotation_state.remove(aid)
                else:
                    self.annotation_state.clear(clear_backdrop=False)
                    removed = -1
                if inner is not None:
                    return await (inner(tool, args) if inspect.iscoroutinefunction(inner) else asyncio.to_thread(inner, tool, args))
                return {"ok": True, "cleared": True, **({"annotation_id": aid, "removed": removed} if aid else {})}

            if tool == "show_mermaid_diagram":
                path["via"] = "diagram"
                mermaid_code = str(args.get("mermaid_code") or "").strip()
                title = str(args.get("title") or "Diagram").strip() or "Diagram"
                try:
                    from distr.core.agent.tools.chat.show_mermaid_diagram import ShowMermaidDiagramTool
                    msg = await asyncio.to_thread(ShowMermaidDiagramTool()._show, mermaid_code, title)
                    ok = not str(msg).startswith("Error:")
                    return {"ok": ok, "title": title, "detail": msg}
                except Exception as exc:
                    return {"ok": False, "error": f"Mermaid diagram failed: {exc}"}

            if tool == "annotate_screen":
                path["via"] = "annotation"
                if union_bounds:
                    self._ensure_overlay(display_bounds=union_bounds, displays=opted_displays)
                kind = str(args.get("kind") or "arrow").strip().lower()
                sem_color = str(args.get("color") or "#22c55e")
                ann_id = str(args.get("annotation_id") or "").strip()
                raw_step = args.get("step")
                try:
                    step_num = max(1, int(raw_step)) if raw_step is not None else 1
                except (TypeError, ValueError):
                    step_num = 1
                if str(args.get("target") or "").strip():
                    query = str(args.get("target") or "").strip()
                    req_ambig = str(args.get("on_ambiguity") or "").strip().lower()
                    found = (
                        await resolver.resolve(query, ambiguity_policy=req_ambig)
                        if req_ambig in ("act", "ask", "stop")
                        else await resolver.resolve(query)
                    )
                    ambig_stop = _capture_resolver_provenance(query, found, prov)
                    if ambig_stop is not None:
                        return ambig_stop
                    if found is None:
                        return {"ok": False, "reason": "target_not_found", "error": f'Could not locate "{query}" to annotate.'}
                    label = str(args.get("text") or found.label or "")
                    t_disp = _display_containing_point(opted_displays, found.x, found.y)
                    if kind == "arrow":
                        go_left = t_disp is None or (found.x - int(t_disp.x)) >= 170
                        go_up = t_disp is None or (found.y - int(t_disp.y)) >= 110
                        tail_x = found.x - 135 if go_left else found.x + 135
                        tail_y = found.y - 75 if go_up else found.y + 75
                        self.annotation_state.show_annotation(
                            "arrow", tail_x, tail_y,
                            x2=found.x, y2=found.y, label=label, semantic_color=sem_color, ttl_s=10.0,
                            annotation_id=ann_id,
                        )
                    elif kind in ("box", "highlight"):
                        fw = int(getattr(found, "width", 0) or 0)
                        fh = int(getattr(found, "height", 0) or 0)
                        bw = max(44, fw + 14) if fw > 0 else 180
                        bh = max(32, fh + 12) if fh > 0 else 80
                        self.annotation_state.show_annotation(
                            kind, found.x - bw // 2, found.y - bh // 2,
                            w=bw, h=bh, label=label, semantic_color=sem_color, ttl_s=10.0,
                            annotation_id=ann_id,
                        )
                    elif kind == "circle":
                        fw = int(getattr(found, "width", 0) or 0)
                        fh = int(getattr(found, "height", 0) or 0)
                        diam = max(56, max(fw, fh) + 18) if (fw > 0 or fh > 0) else 68
                        self.annotation_state.show_annotation(
                            "circle", found.x, found.y, w=diam, h=diam,
                            label=label, semantic_color=sem_color, ttl_s=10.0,
                            annotation_id=ann_id,
                        )
                    elif kind == "step":
                        half_w = (int(found.width) // 2) if int(getattr(found, "width", 0) or 0) > 0 else 16
                        bx_pt = found.x - half_w - 18
                        if t_disp is not None and bx_pt < int(t_disp.x) + 22:
                            bx_pt = found.x + half_w + 18
                        self.annotation_state.show_annotation(
                            "step", bx_pt, found.y,
                            label=label, semantic_color=sem_color, ttl_s=12.0,
                            annotation_id=ann_id, step_num=step_num,
                        )
                    else:
                        self.annotation_state.show_annotation(
                            kind, found.x, found.y, label=label, semantic_color=sem_color, ttl_s=10.0,
                            annotation_id=ann_id, step_num=step_num,
                        )
                    self.annotation_state.agent_cursor.glide_to(found.x, found.y)
                    if inner is not None:
                        await (inner(tool, args) if inspect.iscoroutinefunction(inner) else asyncio.to_thread(inner, tool, args))
                    return {"ok": True, "kind": kind, "x": found.x, "y": found.y, "label": label, "via": found.via}

                # Coordinate-based annotate_screen across single or multi-display union
                ref_bounds = union_bounds or {"x": 0, "y": 0, "width": 1280, "height": 720}
                req_did = str(args.get("display_id") or "").strip()
                if req_did:
                    matched_d = next((d for d in opted_displays if str(d.display_id) == req_did), None)
                    if matched_d is not None:
                        ref_bounds = {"x": int(matched_d.x), "y": int(matched_d.y), "width": int(matched_d.width), "height": int(matched_d.height)}
                bx0, by0 = int(ref_bounds["x"]), int(ref_bounds["y"])
                bw0, bh0 = max(1, int(ref_bounds["width"])), max(1, int(ref_bounds["height"]))
                raw_nx = args.get("norm_x")
                raw_ny = args.get("norm_y")
                nx = max(0.0, min(1.0, float(0.5 if raw_nx is None else raw_nx)))
                ny = max(0.0, min(1.0, float(0.5 if raw_ny is None else raw_ny)))
                px = bx0 + int(round(nx * bw0))
                py = by0 + int(round(ny * bh0))
                raw_nw = args.get("norm_w")
                raw_nh = args.get("norm_h")
                aw = int(round(float(0.0 if raw_nw is None else raw_nw) * bw0))
                ah = int(round(float(0.0 if raw_nh is None else raw_nh) * bh0))
                raw_tnx = args.get("to_norm_x")
                raw_tny = args.get("to_norm_y")
                ax2 = bx0 + int(round(max(0.0, min(1.0, float(nx if raw_tnx is None else raw_tnx))) * bw0))
                ay2 = by0 + int(round(max(0.0, min(1.0, float(ny if raw_tny is None else raw_tny))) * bh0))
                label = str(args.get("text") or ("" if kind in ("box", "highlight", "circle", "step") else kind))
                self.annotation_state.show_annotation(
                    kind, px, py, w=aw, h=ah, x2=ax2, y2=ay2,
                    label=label, norm_x=nx, norm_y=ny, semantic_color=sem_color, ttl_s=10.0,
                    annotation_id=ann_id, step_num=step_num,
                )
                self.annotation_state.agent_cursor.glide_to(ax2 if kind == "arrow" else px, ay2 if kind == "arrow" else py)
                if inner is not None:
                    await (inner(tool, args) if inspect.iscoroutinefunction(inner) else asyncio.to_thread(inner, tool, args))
                return {"ok": True, "kind": kind, "x": px, "y": py, "label": label}

            # Resolve semantic target="..." into exact display_id + norm_x/norm_y when coords omitted
            resolved_args: dict[str, Any] = dict(args)
            _GENERIC_SCROLL_TARGETS = re.compile(
                r"(?i)^(?:the\s+)?(?:email\s+body|body|page|screen|window|document|content|main(?:\s+area|\s+content)?|inbox(?:\s+list)?|list|view|thread|article|feed|pane)$"
            )
            badge_raw = resolved_args.get("badge", resolved_args.get("object_index"))
            if (
                badge_raw is not None
                and str(badge_raw).strip() != ""
                and tool in ("click", "double_click", "right_click", "scroll", "move", "hover")
                and "norm_x" not in resolved_args
                and "norm_y" not in resolved_args
            ):
                badge_hit = self._badge_registry.lookup(badge_raw)
                if badge_hit is None:
                    return {
                        "ok": False,
                        "reason": "badge_not_found",
                        "error": (
                            f"Badge #{badge_raw} is not in the current screen index (stale or unknown). "
                            "Use the latest badge number, target=\"...\", or norm_x/norm_y."
                        ),
                    }
                b_obj, b_rev = badge_hit
                b_disp = _display_containing_point(opted_displays, b_obj.x, b_obj.y)
                if b_disp is None:
                    return {
                        "ok": False,
                        "reason": "badge_outside_shared_displays",
                        "error": f"Badge #{badge_raw} is outside shared displays.",
                    }
                resolved_args["display_id"] = str(b_disp.display_id)
                resolved_args["norm_x"] = (b_obj.x - int(b_disp.x)) / float(max(1, int(b_disp.width)))
                resolved_args["norm_y"] = (b_obj.y - int(b_disp.y)) / float(max(1, int(b_disp.height)))
                resolved_args["verified_target"] = b_obj.label
                resolved_args["target_verified"] = True
                resolved_args["badge"] = int(b_obj.index)
                prov["targeting_source"] = "tree" if b_obj.source == "ax" else ("vision" if b_obj.source == "vision" else "fallback")
                prov["badge_source"] = b_obj.source
                prov["badge_revision"] = b_rev
                prov["chosen_target_name"] = str(b_obj.label or f"badge #{b_obj.index}")
                prov["chosen_target_role"] = str(b_obj.role or "")
                prov["target_match_status"] = "unique"
                prov["selector_or_tree_path"] = str(b_obj.tree_path or f"badge:{b_obj.index}@{b_rev}")
                args = resolved_args
                try:
                    fw = max(24, int(b_obj.width or 120))
                    fh = max(24, int(b_obj.height or 36))
                    self._last_caption_anchor_rect = (int(b_obj.x) - fw // 2, int(b_obj.y) - fh // 2, fw, fh)
                    self._last_caption_anchor_ts = time.monotonic()
                except Exception:
                    pass
            elif (
                tool == "scroll"
                and str(resolved_args.get("target") or "").strip()
                and _GENERIC_SCROLL_TARGETS.match(str(resolved_args.get("target") or "").strip())
                and "norm_x" not in resolved_args
                and "norm_y" not in resolved_args
            ):
                # Never spend 7.5s in cloud vision looking for "email body" / "page" on a scroll
                resolved_args["norm_x"] = 0.5
                resolved_args["norm_y"] = 0.5
                args = resolved_args
            elif (
                tool in ("click", "double_click", "right_click", "scroll", "move", "hover")
                and str(resolved_args.get("target") or "").strip()
                and "norm_x" not in resolved_args
                and "norm_y" not in resolved_args
            ):
                query = str(resolved_args.get("target") or "").strip()
                req_ambig = str(resolved_args.get("on_ambiguity") or "").strip().lower()
                found = None
                if (
                    not query.startswith("@")
                    and last_found_target is not None
                    and (time.monotonic() - float(last_found_target.get("ts") or 0.0)) <= 30.0
                    and _norm_target_key(query) in (last_found_target.get("query_key"), last_found_target.get("label_key"))
                ):
                    found = await resolver.resolve(str(last_found_target["ref"]))
                if found is None:
                    found = (
                        await resolver.resolve(query, ambiguity_policy=req_ambig)
                        if req_ambig in ("act", "ask", "stop")
                        else await resolver.resolve(query)
                    )
                ambig_stop = _capture_resolver_provenance(query, found, prov)
                if ambig_stop is not None:
                    return ambig_stop
                if found is None:
                    if tool == "scroll":
                        resolved_args["norm_x"] = 0.5
                        resolved_args["norm_y"] = 0.5
                        args = resolved_args
                    else:
                        return {
                            "ok": False,
                            "reason": "target_not_found",
                            "error": f'Could not locate "{query}". Try a clearer description or pass norm_x/norm_y directly.',
                        }
                if found is not None:
                    # Re-check pre-action Goal Gate with resolved AX role/label (e.g. AXLink / AXTab during field edit)
                    if self._goal_gate_enabled and cur_goal is not None:
                        gate_resolved = evaluate_pre_action_goal_gate(
                            cur_goal,
                            tool_name=tool,
                            args=args,
                            resolved_target_name=str(found.label or query),
                            resolved_target_role=str(found.role or ""),
                        )
                        prov["goal_gate"] = gate_resolved
                        if not gate_resolved.get("allowed", True):
                            path["via"] = "goal-gate"
                            return _build_goal_gate_refusal(tool, args, gate_resolved, prov)
                    disp = _display_containing_point(opted_displays, found.x, found.y)
                    if disp is None:
                        return {
                            "ok": False,
                            "reason": "target_outside_shared_displays",
                            "error": f'Target "{query}" is outside shared displays.',
                        }
                    resolved_args["display_id"] = str(disp.display_id)
                    resolved_args["norm_x"] = (found.x - int(disp.x)) / float(max(1, int(disp.width)))
                    resolved_args["norm_y"] = (found.y - int(disp.y)) / float(max(1, int(disp.height)))
                    resolved_args["verified_target"] = found.label
                    resolved_args["target_verified"] = True
                    args = resolved_args
                    try:
                        fw = max(24, int(getattr(found, "width", 0) or 120))
                        fh = max(24, int(getattr(found, "height", 0) or 36))
                        self._last_caption_anchor_rect = (int(found.x) - fw // 2, int(found.y) - fh // 2, fw, fh)
                        self._last_caption_anchor_ts = time.monotonic()
                    except Exception:
                        pass

            is_visual = tool in ("annotate_screen", "clear_annotations")
            if not is_visual and opted_displays and present_fn is not None:
                missing = [d for d in opted_displays if not present_fn(d.display_id)]
                if missing:
                    raise DisplayUnavailableError(
                        f'Opted-in display "{missing[0].name}" [id {missing[0].display_id}] disconnected.'
                    )
            with self._lock:
                active_did = self._active_display_id
            try:
                mapped_args = map_action_to_opted_in_displays(
                    tool,
                    args,
                    opted_displays,
                    active_display_id=active_did,
                )
            except PointerConfinementError as exc:
                self._dispatch_event(
                    LiveDuplexEvent("action_blocked", {"name": tool, "reason": "pointer_confinement_rejected"})
                )
                return {"ok": False, "error": str(exc), "reason": "pointer_confinement_rejected"}

            target = inner
            if target is None:
                from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

                def _default_exec(t_name: str, t_args: Mapping[str, Any]) -> Any:
                    return execute_live_desktop_tool(
                        t_name,
                        dict(t_args),
                        require_pinned_coords=True,
                    )

                target = _default_exec

            pointer_action = tool in _POINTER_TOOLS
            keyboard_action = tool in _KEYBOARD_TOOLS
            nonlocal last_click
            expected = None
            if not is_visual:
                if not selection.desktop_control:
                    return {"ok": False, "error": "desktop_control_disabled"}
                if tool == "select_browser_tab":
                    tab_res = await self._select_browser_tab(control, args, path)
                    prov["targeting_source"] = "tree"
                    prov["chosen_target_name"] = str(args.get("name") or "")
                    prov["chosen_target_role"] = "AXTab"
                    prov["selector_or_tree_path"] = f"BrowserTab[{str(args.get('browser') or 'default')}:{str(args.get('name') or '')!r}]"
                    if isinstance(tab_res, Mapping):
                        if tab_res.get("reason") == "ambiguous_tab":
                            cands_list = list(tab_res.get("candidates") or ())
                            req_ambig = str(args.get("on_ambiguity") or "").strip().lower()
                            prov["target_match_status"] = "ambiguous"
                            prov["candidates"] = cands_list
                            prov["candidate_count"] = int(tab_res.get("candidate_count") or len(cands_list) or 2)
                            if req_ambig == "ask":
                                prov["agent_behavior"] = "asked"
                            elif req_ambig == "stop":
                                prov["agent_behavior"] = "stopped"
                            else:
                                prov["agent_behavior"] = "asked" if self._require_foreground_approval else "stopped"
                            prov["guessed_on_ambiguity"] = False
                        elif tab_res.get("ok"):
                            prov["target_match_status"] = "unique"
                            prov["candidate_count"] = 1
                        else:
                            prov["target_match_status"] = "missing"
                    return tab_res
                if failed_text and tool == "press_keys":
                    from distr.core.agent.services.live.gemini_live_desktop import normalize_press_keys
                    if any(k in {"enter", "return", "keypad_enter"} for k in normalize_press_keys(args.get("keys"))[1]):
                        return {"ok": False, "error": "Text entry failed. Verify and enter text before submitting."}
                point = self._cursor_target_for(tool, mapped_args)
                cursor = self.annotation_state.agent_cursor
                if point:
                    glide_s = cursor.glide_to(*point)
                    prov["wait_ms"] = float(prov.get("wait_ms") or 0.0) + glide_s * 1000.0
                    await asyncio.sleep(glide_s)
                bg = self._background_input
                result = None
                before = None
                if control and bg and bg.available():
                    if tool == "focus_window":
                        if self._require_foreground_approval:
                            result = await asyncio.to_thread(control.select, str(args.get("process_name", "")))
                        else:
                            await asyncio.to_thread(control.select, str(args.get("process_name", "")))
                    elif point:
                        await asyncio.to_thread(control.bind_point, point)
                    if point or keyboard_action:
                        can_use_bg = await asyncio.to_thread(control.safe)
                        if not can_use_bg and point and self._background_only_pointer and control.target is not None:
                            # Background-only pointer mode: post directly to the target window's PID
                            # even when that app is frontmost, so the owner's real mouse NEVER moves.
                            can_use_bg = True
                        if can_use_bg:
                            bg.bound_window = control.target
                            before = await asyncio.to_thread(control.signature)
                            if (tool in _CLICK_TOOLS and last_click and last_click[0] == control.target
                                    and not WindowControl.visual_changed(before, last_click[2])
                                    and math.dist(last_click[1], point) <= 12):
                                return {"ok": False, "error": "Repeated click blocked. Inspect the screen and choose a different control."}
                            if not self._background_only_pointer and not await asyncio.to_thread(control.safe):
                                return {"ok": False, "error": "Window changed before input."}
                            if keyboard_action:
                                self._agent_keyboard_busy = True
                                try:
                                    result = await asyncio.to_thread(control.keyboard, tool, mapped_args)
                                finally:
                                    self._agent_keyboard_busy = False
                                    self._agent_keyboard_done_t = time.monotonic()
                            elif point:
                                result = await asyncio.to_thread(self._try_background_pointer_action, tool, mapped_args)
                elif inner and bg and point:
                    result = await asyncio.to_thread(self._try_background_pointer_action, tool, mapped_args)
                elif inner and bg and keyboard_action and hasattr(bg, "keyboard"):
                    self._agent_keyboard_busy = True
                    try:
                        result = await asyncio.to_thread(bg.keyboard, tool, mapped_args)
                    finally:
                        self._agent_keyboard_busy = False
                        self._agent_keyboard_done_t = time.monotonic()
                if result and result.get("via") != "unavailable" and result.get("error") != "window_location_unavailable":
                    path["via"] = result.get("via", "background")
                    if not result.get("ok"):
                        if self._require_foreground_approval or result.get("via") == "stale":
                            return result
                    else:
                        if control and (point or keyboard_action):
                            via = result.get("via", "")
                            if result.get("text_verified"):
                                result["verification"] = "field_readback"
                                result["verified"] = True
                                return result
                            if via == "ax-focus":
                                if point:
                                    cursor.pulse(args.get("action") or tool)
                                result["verification"] = "ax_confirmed"
                                result["verified"] = True
                                return result
                            if via == "ax-press" and before is None:
                                if point:
                                    cursor.pulse(args.get("action") or tool)
                                result["verification"] = "ax_confirmed"
                                result["verified"] = True
                                return result
                            await asyncio.sleep(0.18)
                            after = await asyncio.to_thread(control.signature)
                            changed = WindowControl.visual_changed(before, after)
                            prov["window_sig_measured"] = (before is not None and after is not None)
                            prov["window_visual_changed"] = bool(changed)
                            if changed:
                                if point:
                                    if tool in _DRAG_TOOLS:
                                        cursor.glide_to(mapped_args["to_x"], mapped_args["to_y"])
                                    cursor.pulse(args.get("action") or tool)
                                if tool in _CLICK_TOOLS:
                                    last_click = (control.target, point, before)
                                result["verification"] = "ax_visual_changed" if via == "ax-press" else "window_changed_check_next_frame"
                                result["verified"] = True
                                return result
                            if self._background_only_pointer and point:
                                # Never warp the user's real OS cursor in background-only pointer mode.
                                # If ax-press produced no visual change, try a direct pid-event click
                                # (still zero real mouse movement) before returning.
                                if via == "ax-press" and tool in _CLICK_TOOLS and hasattr(bg, "_pid_click"):
                                    pid_retry = await asyncio.to_thread(
                                        bg._pid_click, float(point[0]), float(point[1]), str(args.get("action") or tool)
                                    )
                                    if pid_retry and pid_retry.get("ok"):
                                        await asyncio.sleep(0.18)
                                        after2 = await asyncio.to_thread(control.signature)
                                        changed2 = WindowControl.visual_changed(before, after2)
                                        prov["window_sig_measured"] = (before is not None and after2 is not None)
                                        prov["window_visual_changed"] = bool(changed2)
                                        if changed2:
                                            cursor.pulse(args.get("action") or tool)
                                            pid_retry["verification"] = "window_changed_check_next_frame"
                                            pid_retry["verified"] = True
                                            return pid_retry
                                # Row/folder open escalation: single pid-events click on an AXRow/AXCell/AXOutlineRow
                                # often selects without opening (leading retry cause in Finder/table runs).
                                req_act = str(args.get("action") or tool).strip().lower()
                                is_row_or_open = (
                                    str(prov.get("chosen_target_role") or "") in ("AXRow", "AXCell", "AXOutlineRow", "AXListItem")
                                    or (cur_goal is not None and cur_goal.verb == "open")
                                )
                                if tool in _CLICK_TOOLS and req_act == "click" and is_row_or_open and hasattr(bg, "_pid_click"):
                                    dbl_retry = await asyncio.to_thread(
                                        bg._pid_click, float(point[0]), float(point[1]), "double_click"
                                    )
                                    if dbl_retry and dbl_retry.get("ok"):
                                        await asyncio.sleep(0.18)
                                        after_dbl = await asyncio.to_thread(control.signature)
                                        changed_dbl = WindowControl.visual_changed(before, after_dbl)
                                        prov["window_sig_measured"] = (before is not None and after_dbl is not None)
                                        prov["window_visual_changed"] = bool(changed_dbl)
                                        if changed_dbl:
                                            cursor.pulse("double_click")
                                            dbl_retry["verification"] = "window_changed_check_next_frame"
                                            dbl_retry["verified"] = True
                                            dbl_retry["escalated_to_double_click"] = True
                                            return dbl_retry
                                cursor.pulse(args.get("action") or tool)
                                if tool in _CLICK_TOOLS:
                                    last_click = (control.target, point, before)
                                measured_no_change = (before is not None and after is not None)
                                if measured_no_change:
                                    return {
                                        "ok": False,
                                        "via": via or "pid-events",
                                        "moved_real_pointer": False,
                                        "verified": False,
                                        "verification": "background_sent_unconfirmed",
                                        "reason": "no_visual_change",
                                        "error": (
                                            "Background click produced no confirmed visual change on the target window. "
                                            "Inspect the next frame or choose a different control instead of repeating the same click."
                                        ),
                                    }
                                return {
                                    "ok": True,
                                    "via": via or "pid-events",
                                    "moved_real_pointer": False,
                                    "verified": False,
                                    "verification": "background_sent_unconfirmed",
                                }
                            if self._require_foreground_approval:
                                if tool in _CLICK_TOOLS:
                                    last_click = (control.target, point, before)
                                return {"ok": False, "verified": False, "verification": "unconfirmed",
                                        "error": "No confirmed visual change. Inspect the next frame before continuing. Do not repeat blindly."}
                            # Background pid-events did not produce a meaningful visual change:
                            # escalate cleanly to foreground execution instead of dead-ending.
                            logger.info("Basejump Live: background %s (%s) unconfirmed; escalating to foreground", tool, via)
                        else:
                            if point:
                                if tool in _DRAG_TOOLS:
                                    cursor.glide_to(mapped_args["to_x"], mapped_args["to_y"])
                                cursor.pulse(args.get("action") or tool)
                            return result

                if self._background_only_pointer and pointer_action and not (inner is not None and self._background_input is None):
                    return {
                        "ok": False,
                        "moved_real_pointer": False,
                        "reason": "background_pointer_unavailable",
                        "error": "Could not deliver background click to that window without moving your mouse.",
                    }
                if self._require_foreground_approval:
                    path["via"] = "permission"
                    prompt = {k: v for k, v in mapped_args.items()
                              if k not in {"_live_owner", "target_verified", "verified_target", "target"}}
                    if control and (keyboard_action or pointer_action):
                        if not bg or not bg._load():
                            return {"ok": False, "error": "Cannot verify the target window."}
                        expected, owner = await asyncio.to_thread(control.foreground_target, point)
                        if not expected:
                            return {"ok": False, "error": "No identifiable target window. Select a visible control."}
                        if keyboard_action and control.target and control.target != expected:
                            return {"ok": False, "error": "The active window is not the intended keyboard target. Ask the user to select it."}
                        if owner:
                            prompt["_live_owner"] = owner
                    if not await self._approve_foreground(tool, prompt):
                        if control:
                            control.target = None
                        return {"ok": False, "reason": "foreground_denied", "error": "Foreground control denied. Stop and wait for the user."}
                    if present_fn and any(not present_fn(d.display_id) for d in opted_displays):
                        return {"ok": False, "error": "display_disconnected"}
                    if control:
                        if expected and (await asyncio.to_thread(control.foreground_target, point))[0] != expected:
                            return {"ok": False, "error": "The approved window changed. Action cancelled."}
                        control.target = expected
                        if expected:
                            before = await asyncio.to_thread(control.signature)
                else:
                    if present_fn and any(not present_fn(d.display_id) for d in opted_displays):
                        return {"ok": False, "error": "display_disconnected"}
                    if control and bg and bg._load():
                        if point:
                            expected, _ = await asyncio.to_thread(control.foreground_target, point)
                            if expected:
                                control.target = expected
                        if control.target:
                            before = await asyncio.to_thread(control.signature)
            if pointer_action or keyboard_action:
                self._agent_acting_count += 1
            if keyboard_action:
                self._agent_keyboard_busy = True
            if pointer_action:
                self._agent_pointer_tool = tool
                self._note_injected_target(tool, mapped_args)
                # Ignore only the motion from this approved foreground action.
                self._agent_pointer_busy = True
                self._agent_expected_xy = None
                self._agent_drag_segment = None
                start = self._read_pointer_pos()
                glide_to = self._cursor_target_for(tool, mapped_args)
                if start is not None and glide_to is not None:
                    self._agent_pointer_path = (start, glide_to)
                # The foreground sidecar positions the pointer itself. Avoid a second
                # asynchronous warp that could outlive a cancelled approval.
                if tool in _DRAG_TOOLS and glide_to is not None:
                    try:
                        self._agent_drag_segment = (
                            glide_to,
                            (int(mapped_args.get("to_x")), int(mapped_args.get("to_y"))),
                        )
                    except (TypeError, ValueError):
                        self._agent_drag_segment = None
            try:
                if self._require_foreground_approval and expected and (await asyncio.to_thread(control.foreground_target, point))[0] != expected:
                    return {"ok": False, "error": "The approved window changed. Action cancelled."}
                path["via"] = "annotation" if is_visual else ("approved-foreground" if self._require_foreground_approval else "foreground")
                if inspect.iscoroutinefunction(target):
                    res = await target(tool, mapped_args)
                else:
                    res = await asyncio.to_thread(target, tool, mapped_args)
                    if inspect.isawaitable(res):
                        res = await res
                if not is_visual and point and isinstance(res, dict) and res.get("ok"):
                    if tool in _DRAG_TOOLS:
                        self.annotation_state.agent_cursor.glide_to(mapped_args["to_x"], mapped_args["to_y"])
                    self.annotation_state.agent_cursor.pulse(args.get("action") or tool)
                if control and (pointer_action or keyboard_action) and isinstance(res, dict) and res.get("ok"):
                    if res.get("text_verified"):
                        res["verification"] = "field_readback"
                        res["verified"] = True
                    elif expected or control.target:
                        await asyncio.sleep(0.18)
                        after = await asyncio.to_thread(control.signature)
                        changed = WindowControl.visual_changed(before, after)
                        prov["window_sig_measured"] = (before is not None and after is not None)
                        prov["window_visual_changed"] = bool(changed)
                        if changed:
                            res["verification"] = "foreground_visual_changed"
                            res["verified"] = True
                        elif self._require_foreground_approval:
                            return {"ok": False, "verified": False, "verification": "unconfirmed",
                                    "error": "Input sent but no visual change confirmed. Inspect the field or window."}
                        else:
                            res["verification"] = "foreground_sent_unconfirmed"
                            res["verified"] = False
                return res
            finally:
                if pointer_action:
                    # Rebase the yield monitor on wherever the real pointer ended up.
                    self._agent_pointer_busy = False
                    self._agent_pointer_done = True
                if keyboard_action:
                    self._agent_keyboard_busy = False
                    self._agent_keyboard_done_t = time.monotonic()
                if pointer_action or keyboard_action:
                    self._agent_acting_count = max(0, self._agent_acting_count - 1)

        _executor._handles_annotations = True  # type: ignore[attr-defined]
        return _executor

    # ------------------------------------------------------------------
    # Interruptible CONFIRM verdict bridge (defaults to deny)
    # ------------------------------------------------------------------

    def _current_frontmost_owner_fast(self) -> str:
        try:
            from distr.core.agent.services.live.live_control import get_frontmost_app_info

            info = get_frontmost_app_info() or {}
            return str(info.get("owner") or info.get("frontmost_owner") or "")
        except Exception:
            return ""

    def _pointer_deictic_target_snapshot(self) -> Optional[dict[str, Any]]:
        try:
            snap = self._pointer_intent.snapshot() if hasattr(self._pointer_intent, "snapshot") else None
            if isinstance(snap, Mapping) and snap.get("label"):
                return dict(snap)
        except Exception:
            pass
        return None

    def _show_ghost_confirmation_overlay(self, card: Any) -> None:
        try:
            self.annotation_state.show_annotation(
                "box",
                int(card.x) - int(card.width) // 2,
                int(card.y) - int(card.height) // 2,
                w=int(card.width),
                h=int(card.height),
                label=f"{card.prompt_text} ({card.approve_hint} | {card.cancel_hint})",
                ttl_s=30.0,
            )
        except Exception:
            pass

    def zero_cloud_telemetry(self) -> dict[str, Any]:
        return self._zero_cloud_router.telemetry()

    def hud_telemetry_pill(self) -> str:
        return self._format_hud_telemetry_pill(
            self._zero_cloud_router.telemetry(),
            window_pin=self._window_only_guard.pin,
        )

    def pin_active_window(self, snapshot: Mapping[str, Any], *, expected_token: str) -> Any:
        pin = self._window_only_guard.select(snapshot, expected_token=expected_token)
        try:
            holder = self._desktop_acting_lease.acquire(
                "base_jump_live",
                task_label=f"pinned:{pin.window_id}",
                window_pin=pin,
            )
            self._window_pin_lease_token = holder.token
        except Exception:
            pass
        return pin

    def unpin_window(self) -> None:
        self._window_only_guard.clear()
        tok = self._window_pin_lease_token
        self._window_pin_lease_token = None
        if tok:
            try:
                self._desktop_acting_lease.release(tok)
            except Exception:
                pass

    async def _request_confirmation(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        verdict: GateVerdict,
    ) -> bool:
        from distr.core.decide.local import classify_action_cost

        loop = asyncio.get_running_loop()
        req_id = f"confirm-{uuid.uuid4().hex[:8]}"
        fut: asyncio.Future[bool] = loop.create_future()
        with self._lock:
            self._pending_confirm = (req_id, fut)
        target_lbl = str((args or {}).get("target") or (args or {}).get("text") or tool_name)
        cost_cat = classify_action_cost(f"{target_lbl} {verdict.reason}") or "confirm"
        self._ghost_hud.present(
            request_id=req_id,
            target_label=target_lbl,
            cost_category=cost_cat,
            x=int((args or {}).get("x") or 400),
            y=int((args or {}).get("y") or 300),
            window_owner=self._current_frontmost_owner_fast(),
        )
        try:
            self.confirmation_requested.emit(req_id, str(tool_name), dict(args or {}), str(verdict.reason))
            return bool(await fut)
        except asyncio.CancelledError:
            self._ghost_hud.resolve(req_id, approved=False)
            return False
        finally:
            with self._lock:
                if self._pending_confirm and self._pending_confirm[0] == req_id:
                    self._pending_confirm = None
            try:
                self.confirmation_cleared.emit()
            except RuntimeError:
                pass

    def resolve_confirmation(
        self,
        request_id: str,
        approved: bool,
        *,
        current_window_owner: Optional[str] = None,
        target_still_unique: bool = True,
    ) -> None:
        """Resolve an active CONFIRM prompt from the UI thread (fails closed on window/target drift)."""
        with self._lock:
            pending = self._pending_confirm
            loop = self._loop
        if pending is None or loop is None or loop.is_closed():
            return
        req_id, fut = pending
        if request_id and req_id != request_id:
            return
        cur_owner = current_window_owner if current_window_owner is not None else self._current_frontmost_owner_fast()
        ghost_ok, _ghost_reason = self._ghost_hud.resolve(
            req_id,
            approved=bool(approved),
            current_window_owner=cur_owner,
            target_still_unique=bool(target_still_unique),
        )
        final_approved = bool(approved and ghost_ok)

        def _set() -> None:
            if not fut.done():
                fut.set_result(final_approved)

        try:
            loop.call_soon_threadsafe(_set)
        except RuntimeError:
            pass

    def _cancel_pending_confirmation(self) -> None:
        """Deny and clear any in-flight confirmation prompt immediately."""
        with self._lock:
            pending = self._pending_confirm
            loop = self._loop
            self._pending_confirm = None
        if pending is not None and loop is not None and not loop.is_closed():
            _, fut = pending

            def _deny() -> None:
                if not fut.done():
                    fut.set_result(False)

            try:
                loop.call_soon_threadsafe(_deny)
            except RuntimeError:
                pass
        try:
            self.confirmation_cleared.emit()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # Interrupt / Stop / Audio sink cleanup
    # ------------------------------------------------------------------

    def _emit_native_tts_level(self, event_name: str, payload: dict[str, Any]) -> None:
        if event_name != "tts_level" or not isinstance(payload, Mapping):
            return
        levels = payload.get("levels")
        if not levels:
            return
        bands = payload.get("bands") or []
        hop_ms = int(payload.get("hop_ms") or 20)
        try:
            self.native_tts_levels.emit(list(levels), list(bands), hop_ms)
        except RuntimeError:
            pass

    def _feed_native_tts_lip_sync(self, pcm: bytes, sample_rate: int = OUT_RATE_HZ) -> None:
        if not pcm:
            return
        if not self._native_tts_talking:
            self._native_tts_talking = True
            try:
                self.native_tts_talking_changed.emit(True)
            except RuntimeError:
                pass
        tap = self._native_tts_tap
        if tap is None:
            return
        try:
            import numpy as np

            usable = len(pcm) - (len(pcm) % 2)
            if usable <= 0:
                return
            samples = np.frombuffer(pcm[:usable], dtype=np.int16).astype(np.float32) / 32768.0
            tap.feed(samples, int(sample_rate or OUT_RATE_HZ))
        except Exception:
            pass

    def _stop_native_tts_lip_sync(self) -> None:
        tap = self._native_tts_tap
        if tap is not None and hasattr(tap, "reset"):
            try:
                tap.reset()
            except Exception:
                pass
        if self._native_tts_talking:
            self._native_tts_talking = False
            try:
                self.native_tts_talking_changed.emit(False)
            except RuntimeError:
                pass

    def _flush_audio_sink(self) -> None:
        with self._lock:
            sink = self._audio_sink
        if sink is not None and hasattr(sink, "flush"):
            try:
                sink.flush()
            except Exception:
                pass
        self._stop_native_tts_lip_sync()

    def _close_audio_sink(self) -> None:
        with self._lock:
            sink = self._audio_sink
            self._audio_sink = None
        if sink is not None and hasattr(sink, "close"):
            try:
                sink.close()
            except Exception:
                pass
        self._stop_native_tts_lip_sync()

    def interrupt(self, reason: str = "user_interrupt") -> None:
        """Yield desktop control, flush voice output, deny pending confirmation, and cancel in-flight action."""
        self._flush_audio_sink()
        self._cancel_pending_confirmation()
        desktop_acting_lease.force_release(reason=reason)
        self.annotation_state.clear(clear_backdrop=False)
        with self._lock:
            loop = self._loop
            ev = self._interrupt_event
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    async def _wrap_pause_gated_mic(self, inner: Any) -> AsyncIterator[bytes]:
        """Drop/suppress mic chunks while Basejump Live is quick-paused for dictation or agent PTT."""
        async for chunk in inner:
            if self._paused_for_hotkey.is_set():
                continue
            yield chunk

    def pause_for_hotkey(self, reason: str = "hotkey") -> bool:
        """Instantly mute Basejump Live mic and interrupt playback while user dictates or uses agent PTT."""
        self._hotkey_pause_reason = str(reason or "hotkey")
        self._paused_for_hotkey.set()
        duplex = getattr(self, "_vpio_duplex", None)
        if duplex is not None and hasattr(duplex, "clear"):
            try:
                duplex.clear()
            except Exception:
                pass
        label = "dictation" if "dictat" in self._hotkey_pause_reason.lower() else "agent voice"
        show_cap = getattr(self, "show_status_caption", None)
        if callable(show_cap):
            try:
                show_cap(f"Basejump Live paused for {label}...")
            except Exception:
                pass
        logger.info("Basejump Live quick-paused for hotkey (%s)", self._hotkey_pause_reason)
        return True

    def resume_after_hotkey(self) -> bool:
        """Resume Basejump Live mic forwarding after dictation / agent PTT finishes."""
        was_paused = self._paused_for_hotkey.is_set()
        self._paused_for_hotkey.clear()
        self._hotkey_pause_reason = ""
        if was_paused:
            show_cap = getattr(self, "show_status_caption", None)
            if callable(show_cap):
                try:
                    show_cap("Basejump Live resumed")
                except Exception:
                    pass
            logger.info("Basejump Live resumed after hotkey pause")
        return was_paused

    def _schedule_speculative_preground(self, partial_text: str) -> None:
        try:
            self._zero_cloud_router.pre_resolve_partial(partial_text)
        except Exception:
            pass
        """Asynchronously pre-ground partial spoken targets via local ANE OCR while the user is still speaking."""
        text = " ".join(str(partial_text or "").split())
        if len(text) < 4 or self._paused_for_hotkey.is_set():
            return
        now = time.monotonic()
        with self._lock:
            if self._speculative_inflight or (now - self._speculative_last_ts) < 0.15:
                return
            frame_fn = self._speculative_frame_provider
            bounds = self._speculative_bounds
            if frame_fn is None:
                return
            self._speculative_last_ts = now
            self._speculative_inflight = True

        def _worker() -> None:
            try:
                from distr.core.agent.services.live.ane_grounder import (
                    get_speculative_target_cache,
                    is_ane_grounder_available,
                )

                cache = get_speculative_target_cache()
                if not cache.extract_candidate_target(text):
                    return
                if not is_ane_grounder_available():
                    return
                frame_res = frame_fn()
                if frame_res is None:
                    return
                img = frame_res[0] if isinstance(frame_res, tuple) else frame_res
                fbounds = (
                    frame_res[1]
                    if (isinstance(frame_res, tuple) and len(frame_res) >= 2 and isinstance(frame_res[1], Mapping))
                    else bounds
                )
                if img is not None and isinstance(fbounds, Mapping):
                    hit = cache.preground_from_partial_speech(text, img, bounds=fbounds)
                    if hit is not None and float(hit.confidence) >= 0.85:
                        if self._live_predictive_cursor and self._live_profile in ("reflex", "balanced"):
                            self.annotation_state.agent_cursor.set_predictive_lock(
                                hit.x,
                                hit.y,
                                label=hit.label,
                                ttl_s=1.2,
                                duration_s=0.14,
                            )
                            self.annotation_state.show_target_preview(
                                int(hit.x),
                                int(hit.y),
                                label=hit.label,
                                ttl_s=1.2,
                            )
            except Exception:
                logger.debug("Speculative partial pre-ground skipped", exc_info=True)
            finally:
                with self._lock:
                    self._speculative_inflight = False

        threading.Thread(target=_worker, name="basejump-speculative-preground", daemon=True).start()

    def _try_fire_instant_reflex(self, utterance: str) -> bool:
        """Fire <20ms model-free instant reflexes (scroll, page, next/prev tab, back, reload, undo, zoom)."""
        if self._paused_for_hotkey.is_set() or not self._live_local_reflexes:
            return False
        with self._lock:
            executor = self._pinned_executor
            loop = self._loop
            last_scroll = self._last_instant_scroll
        if executor is None or loop is None or loop.is_closed():
            return False
        try:
            from distr.core.instant_commands import NOTCH_PX, match_instant

            fg_app = ""
            try:
                from distr.core.agent.services.live.actuator import _default_foreground_inspector

                fg_app = str((_default_foreground_inspector() or {}).get("frontmost_owner") or "")
            except Exception:
                fg_app = ""
            now_mono = time.monotonic()
            intent = match_instant(
                utterance,
                platform="macos",
                last_scroll=last_scroll,
                now=now_mono,
                app=fg_app,
            )
        except Exception:
            return False
        tool_name = ""
        tool_args: dict[str, Any] = {"_from_instant_reflex": True}
        caption = ""

        if intent is None:
            # 0. Check ZeroCloudRouter (Tier 0-3 fast path: stop, rewind, scroll, saved FlightTemplate, deictic, scene graph)
            try:
                zc_dec = self._zero_cloud_router.route(utterance)
            except Exception:
                zc_dec = None
            if zc_dec is not None and zc_dec.handled_locally and zc_dec.step:
                z_verb = str(zc_dec.step.get("verb") or "").strip().lower()
                if z_verb in ("scroll", "click", "press_keys"):
                    tool_name = z_verb
                    for k, v in zc_dec.step.items():
                        if k != "verb":
                            tool_args[k] = v
                    caption = f"{zc_dec.reason} ({zc_dec.route_ms:.1f}ms, $0)"
                    self.annotation_state.record_action_step(caption, via=zc_dec.tier)

        if intent is None and not tool_name:
            # 1. Check Semantic Shortcut Router (Voice Rewind/Undo or Compiled Muscle-Memory Routine)
            try:
                from distr.core.agent.services.live.semantic_shortcuts import match_semantic_shortcut

                shortcut = match_semantic_shortcut(
                    utterance,
                    rewind_stack=self._rewind_stack,
                    routine_store=self._routine_store,
                    fg_app=fg_app,
                )
            except Exception:
                shortcut = None

            if shortcut is not None:
                if shortcut.kind == "rewind" and isinstance(shortcut.inverse_step, dict):
                    inv = shortcut.inverse_step
                    verb = str(inv.get("verb") or "").strip().lower()
                    if verb == "press_keys" and inv.get("keys"):
                        tool_name = "press_keys"
                        tool_args["keys"] = str(inv["keys"])
                    elif verb == "scroll":
                        tool_name = "scroll"
                        tool_args.update({"direction": str(inv.get("direction") or "up"), "amount": 3, "norm_x": 0.5, "norm_y": 0.5})
                    elif verb == "click" and inv.get("target_query"):
                        tool_name = "click"
                        tool_args["target"] = str(inv["target_query"])
                    elif verb == "activate_browser_tab" and inv.get("target_query"):
                        tool_name = "activate_browser_tab"
                        tool_args["tab_title"] = str(inv["target_query"])
                    if tool_name:
                        caption = shortcut.caption
                        self.annotation_state.record_action_step(caption, via="rewind")
                elif shortcut.kind == "routine" and shortcut.routine is not None:
                    routine = shortcut.routine
                    self.annotation_state.record_action_step(shortcut.caption, via="routine")

                    async def _run_routine_commands() -> None:
                        from distr.core.safety.commands import parse_command_line

                        for line in routine.commands:
                            cmd = parse_command_line(line)
                            if cmd is None:
                                continue
                            await executor(
                                cmd.kind,
                                {"target": cmd.target, "text": cmd.text, "keys": cmd.keys, "_from_routine": routine.slug},
                            )

                    try:
                        asyncio.run_coroutine_threadsafe(_run_routine_commands(), loop)
                        logger.info("Basejump Live muscle-memory routine dispatched: %s", routine.slug)
                        return True
                    except RuntimeError:
                        return False

        if intent is None and not tool_name and self._live_menubar_reflexes_enabled:
            # 1b. Zero-cost AXMenuBar Reflex (<15 ms, $0 cloud) for native macOS app commands
            try:
                fg_info = _default_foreground_inspector() or {}
                fg_pid = int(fg_info.get("frontmost_pid") or 0)
                if fg_pid > 0:
                    mb_match = self._menubar_router.match(utterance, pid=fg_pid)
                    if mb_match is not None and self._menubar_router.execute(mb_match):
                        self.annotation_state.record_action_step(mb_match.caption, via="menubar_reflex")
                        logger.info("Basejump Live AXMenuBar reflex executed: %s", mb_match.caption)
                        return True
            except Exception:
                pass

        if intent is None and not tool_name:
            # 2. In Reflex profile, allow high-confidence, non-destructive pre-grounded targets
            # from SpeculativeTargetCache to dispatch immediately (still guarded by SafetyGate).
            if self._live_profile != "reflex":
                return False
            utt_low = str(utterance or "").lower()
            _destructive_words = (
                "delete", "remove", "erase", "trash", "send", "submit", "pay", "purchase",
                "buy", "transfer", "confirm", "quit", "close", "shutdown", "reset", "drop",
            )
            if any(w in utt_low for w in _destructive_words):
                return False
            try:
                from distr.core.agent.services.live.ane_grounder import get_speculative_target_cache

                cache = get_speculative_target_cache()
                cand_query = cache.extract_candidate_target(utterance)
                hit = cache.lookup(cand_query) if cand_query else None
                if hit is None or float(hit.confidence) < 0.90:
                    return False
                tool_name = "click"
                tool_args.update(
                    {
                        "target": hit.label,
                        "x": int(hit.x),
                        "y": int(hit.y),
                        "_speculative_reflex": True,
                    }
                )
                caption = f"Clicked {hit.label}"
            except Exception:
                return False
        elif intent.kind in ("scroll", "repeat"):
            dy = int(intent.dy or 0)
            if intent.pages:
                dy = int(round(float(intent.pages) * 5.0 * NOTCH_PX))
            if dy == 0:
                return False
            direction = "down" if dy > 0 else "up"
            amount = max(1, min(15, int(round(abs(dy) / float(NOTCH_PX)))))
            tool_name = "scroll"
            tool_args.update({"direction": direction, "amount": amount, "norm_x": 0.5, "norm_y": 0.5})
            caption = f"Scrolled {direction}"
            with self._lock:
                self._last_instant_scroll = (now_mono, 0, dy)
        elif intent.kind == "press" and intent.keys:
            keys_str = "+".join(intent.keys)
            tool_name = "press_keys"
            tool_args["keys"] = keys_str
            caption = f"Pressed {keys_str}"
        else:
            return False

        with self._lock:
            self._recent_instant_reflex = (tool_name, now_mono)
            self._silent_action_turn_until = max(self._silent_action_turn_until, now_mono + 5.0)
            self._speech_turn_muted = True
        self._flush_audio_sink()
        self._queue_caption_event(LiveDuplexEvent("barge_in", {"source": "instant_reflex"}))

        async def _run_reflex() -> None:
            try:
                await executor(tool_name, tool_args)
            except Exception as exc:
                logger.debug("Basejump Live instant reflex %s failed: %s", tool_name, exc)

        try:
            asyncio.run_coroutine_threadsafe(_run_reflex(), loop)
        except RuntimeError:
            return False

        logger.info("Basejump Live quick-fire reflex dispatched: %s %s", tool_name, tool_args)
        return True

    def stop(self, reason: str = "user_stopped") -> None:
        """Stop the background session, flush/close audio sink, deny pending confirms, stop pointer monitor, and hide overlay."""
        if self._history:
            self._history.record("stop", reason=reason)
            self._history = None
        self._pointer_timer.stop()
        self._stop_keyboard_monitor()
        self._cancel_pending_confirmation()
        self._flush_audio_sink()
        self._agent_tts_streamer.reset()
        self._interrupt_agent_tts()
        with _ACTIVE_LIVE_BRIDGE_LOCK:
            global _ACTIVE_LIVE_BRIDGE
            if _ACTIVE_LIVE_BRIDGE is self:
                _ACTIVE_LIVE_BRIDGE = None
        desktop_acting_lease.force_release(reason=reason)
        self.annotation_state.clear()
        self.annotation_state.agent_cursor.hide()
        self._close_overlay()
        self._close_caption()
        self._flush_and_sync_live_turn(reason=reason)

        with self._lock:
            loop = self._loop
            stop_ev = self._stop_signal
            flag = self._stream_stop_flag
            thread = self._thread

        self._paused_for_hotkey.clear()
        self._hotkey_pause_reason = ""
        with self._lock:
            self._pinned_executor = None
            self._speculative_frame_provider = None
            self._speculative_bounds = None
            self._speculative_inflight = False
            self._last_instant_scroll = None
            self._recent_instant_reflex = None
        if flag is not None:
            flag.set()
        if loop is not None and stop_ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_ev.set)
            except RuntimeError:
                pass

        def _finish_teardown() -> None:
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=3.0)
            self._close_audio_sink()
            self._close_vpio_duplex()
            with self._lock:
                self._ptt_active = False
                rec = self._recorder
                sel_snap = self._active_selection or getattr(self, "_last_selection", None)
                self._recorder = None
                if self._thread is thread:
                    self._thread = None
            if rec is not None:
                self._finalize_run_metrics_and_ledger(rec, sel_snap, reason)

        # Never stall the Qt GUI event loop for up to 3 seconds waiting on thread.join():
        # offload teardown to a daemon thread when running on a live Qt GUI thread.
        app_inst = QtWidgets.QApplication.instance()
        is_real_gui = bool(
            app_inst is not None
            and self._on_gui_thread()
            and getattr(QtGui.QGuiApplication, "platformName", lambda: "")() != "offscreen"
        )
        if is_real_gui and thread is not None and thread.is_alive():
            threading.Thread(target=_finish_teardown, name="live-desktop-stop-teardown", daemon=True).start()
        else:
            _finish_teardown()

    # ------------------------------------------------------------------
    # Visual overlay & physical mouse yield helpers
    # ------------------------------------------------------------------

    def _on_gui_thread(self) -> bool:
        try:
            return QtCore.QThread.currentThread() is self.thread()
        except RuntimeError:
            return True

    def _run_overlay_call(self, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:
            logger.debug("Live overlay call failed: %s", exc)

    def _ensure_overlay(
        self,
        *,
        display_bounds: Optional[Mapping[str, int]] = None,
        displays: Optional[Sequence[LiveDisplayOption]] = None,
    ) -> None:
        # Qt widgets (NSWindow on macOS) must be created and shown on the Qt main thread.
        if not self._on_gui_thread():
            self._overlay_call.emit(
                lambda: self._ensure_overlay(display_bounds=display_bounds, displays=displays)
            )
            return
        # On macOS ("Displays have separate Spaces"), a single NSWindow spanning multiple
        # monitors gets clipped to one monitor. Spawn one overlay per display sharing
        # self.annotation_state so the drawn agent cursor is visible on every monitor.
        target_bounds_list: list[Optional[Mapping[str, int]]] = []
        if displays and len(displays) > 1:
            for d in displays:
                target_bounds_list.append(
                    {"x": int(d.x), "y": int(d.y), "width": int(d.width), "height": int(d.height)}
                )
        else:
            target_bounds_list.append(display_bounds)

        bounds_key = tuple(
            (int(b.get("x", 0)), int(b.get("y", 0)), int(b.get("width", 0)), int(b.get("height", 0)))
            if isinstance(b, Mapping) else None
            for b in target_bounds_list
        )
        if self._overlay_widgets:
            if self._overlay_bounds_key == bounds_key:
                for w in self._overlay_widgets:
                    try:
                        if hasattr(w, "show"):
                            w.show()
                        if hasattr(w, "ensure_pinned"):
                            w.ensure_pinned()
                    except Exception:
                        pass
                return
            self._close_overlay()

        created: list[Any] = []
        for bounds in target_bounds_list:
            try:
                try:
                    widget = self._overlay_factory(self.annotation_state, display_bounds=bounds)
                except TypeError:
                    widget = self._overlay_factory(self.annotation_state)
                if widget is not None:
                    if hasattr(widget, "show"):
                        widget.show()
                    if hasattr(widget, "ensure_pinned"):
                        widget.ensure_pinned()
                    created.append(widget)
            except Exception as exc:
                logger.debug("LiveDesktopRuntimeBridge overlay unavailable: %s", exc)
        self._overlay_widgets = created
        self._overlay_widget = created[0] if created else None
        self._overlay_bounds_key = bounds_key if created else None

    def _close_overlay(self) -> None:
        if not self._on_gui_thread():
            self._overlay_call.emit(self._close_overlay)
            return
        widgets = list(self._overlay_widgets)
        if self._overlay_widget is not None and self._overlay_widget not in widgets:
            widgets.append(self._overlay_widget)
        self._overlay_widgets = []
        self._overlay_widget = None
        self._overlay_bounds_key = None
        for widget in widgets:
            try:
                if hasattr(widget, "close"):
                    widget.close()
                elif hasattr(widget, "hide"):
                    widget.hide()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Live reply captions (transcript_model -> bottom-centre pill on the Qt main thread)
    # ------------------------------------------------------------------

    _CAPTION_STOP_KINDS = (
        "emergency_stop",
        "stop_command",
        "budget_exceeded",
        "error",
        "closed",
        "disconnected",
        "reconnect",
        "reconnecting",
        "session_ended",
        "display_lost",
    )
    _CAPTION_RESET_KINDS = ("transcript_user", "barge_in", "action_interrupted")

    def _queue_caption_event(self, event: Any) -> None:
        # Called from the Live worker thread: only emit; the queued slot runs on the GUI thread.
        try:
            self._caption_event.emit(event)
        except RuntimeError:
            pass

    def _ensure_caption(self) -> Any:
        if not self._on_gui_thread():
            return None
        if self._caption_widget is None:
            try:
                self._caption_widget = self._caption_factory()
            except Exception as exc:
                logger.debug("Live caption overlay unavailable: %s", exc)
                self._caption_widget = None
        return self._caption_widget

    def _reset_caption_buffer(self) -> None:
        self._caption_buffer = ""
        self._caption_transcript_id = ""
        self._caption_turn_done = False

    def _hide_caption(self) -> None:
        widget = self._caption_widget
        self._reset_caption_buffer()
        if widget is not None and hasattr(widget, "hide_caption"):
            try:
                widget.hide_caption()
            except Exception as exc:
                logger.debug("Live caption hide failed: %s", exc)

    def _close_caption(self) -> None:
        if not self._on_gui_thread():
            self._overlay_call.emit(self._close_caption)
            return
        widget = self._caption_widget
        self._caption_widget = None
        self._reset_caption_buffer()
        if widget is not None:
            try:
                if hasattr(widget, "hide_caption"):
                    widget.hide_caption()
                widget.close()
            except Exception:
                pass

    def show_status_caption(self, text: str) -> None:
        """Display a brief non-focus-stealing status prompt in the bottom-centre caption pill."""
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned or not self.is_running:
            return
        if not self._on_gui_thread():
            self._overlay_call.emit(lambda t=cleaned: self.show_status_caption(t))
            return
        self._caption_buffer = cleaned
        self._caption_transcript_id = ""
        self._caption_turn_done = True
        widget = self._ensure_caption()
        if widget is not None and hasattr(widget, "show_caption"):
            cstyle = self.annotation_state.contrast_for_point(0, 0, norm_x=0.5, norm_y=0.90)
            try:
                widget.show_caption(cleaned, contrast_style=cstyle)
            except TypeError:
                widget.show_caption(cleaned)
            except Exception as exc:
                logger.debug("Live status caption failed: %s", exc)

    @property
    def synced_chat_turns(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._synced_chat_turns]

    def _deliver_flushed_live_turn(self, flushed: Optional[Mapping[str, Any]]) -> None:
        if not flushed or not self._sync_with_active_chat:
            return
        try:
            persisted = persist_live_turn_to_chat(flushed, chat_id=self._chat_id)
        except Exception as exc:
            logger.warning("Basejump Live chat persistence failed: %s", exc)
            persisted = None
        payload = dict(persisted) if isinstance(persisted, Mapping) else dict(flushed)
        with self._lock:
            self._synced_chat_turns.append(payload)
        sink = self._chat_turn_sink
        if callable(sink):
            try:
                sink(payload)
            except Exception as exc:
                logger.debug("Basejump Live chat_turn_sink callback failed: %s", exc)
        try:
            self.chat_turn_synced.emit(dict(payload))
        except RuntimeError:
            pass
        try:
            self.event_received.emit(LiveDuplexEvent("chat_turn_synced", payload))
        except RuntimeError:
            pass

    def _flush_and_sync_live_turn(self, *, reason: str = "turn_complete") -> None:
        if not self._sync_with_active_chat:
            self._turn_memory_buffer.flush(reason=reason)
            return
        flushed = self._turn_memory_buffer.flush(reason=reason)
        if flushed is not None:
            self._deliver_flushed_live_turn(flushed)

    @staticmethod
    def _is_routine_action_chatter(text: str) -> bool:
        """Return True for redundant pre-action or post-action process narration that should never clutter captions."""
        raw = " ".join(str(text or "").split()).strip()
        if not raw:
            return True
        # Never suppress structured multi-point cards or direct questions/blockers
        if "\n" in raw or "?" in raw:
            return False
        low = raw.lower().strip(" .!,")
        if any(w in low for w in ("fail", "error", "couldn't", "could not", "unable", "blocked", "can't", "cannot", "which", "confirm")):
            return False
        if low in (
            "done", "all done", "okay", "ok", "got it", "sure", "alright", "right",
            "scrolled", "scrolled down", "scrolled up", "clicked", "opened", "verified",
            "succeeded", "completed", "okay done", "ok done", "all set", "there you go",
            "and there you go", "on it", "one sec", "one second", "hold on",
        ):
            return True
        if re.match(
            r"^(?:(?:sure|okay|ok|alright|oh|right|got it|yeah|yes|so|now|well)[,\s]+)*(?:right here[\s.,…]*)*"
            r"(?:(?:i(?:'ve| have|'ll| will|'m| am)?|let(?:'s| us| me))\s+)?"
            r"(?:(?:just|going to|gonna|about to|trying to|currently|now)\s+)*"
            r"(?:get\s+that\s+\w+\s+open|scroll(?:ed|ing)?|click(?:ed|ing)?|open(?:ed|ing)?|switch(?:ed|ing)?|"
            r"navigat(?:e|ed|ing)|typ(?:e|ed|ing)|press(?:ed|ing)?|check(?:ed|ing)?|verif(?:y|ied|ying)|"
            r"confirm(?:ed|ing)?|mov(?:e|ed|ing)|select(?:ed|ing)?|pull(?:ed|ing)?\s+up|bring(?:ing)?\s+up|"
            r"head(?:ing)?\s+over|go(?:ing)?\s+to|take\s+a\s+look|look(?:ing)?\s+(?:at|for|over|into)|"
            r"search(?:ing)?\s+for|find(?:ing)?|locat(?:e|ing)|see(?:ing)?\s+(?:if|where))\b",
            low,
        ) and len(low) <= 280:
            return True
        if re.search(
            r"\b(?:checked that|verified that|confirmed that|it succeeded|that succeeded|"
            r"i'll scroll|i'm going to|i'm looking|i am looking|i'm checking|i'm searching|"
            r"let's get that|let me scroll|let me open|let me click|let me check|let me look|let me find|let me see|"
            r"scrolling down|scrolling up|opening the|clicking the|clicking on|switching to|looking for|looking at)\b",
            low,
        ) and len(low) <= 280:
            return True
        return False

    def _handle_caption_event(self, event: Any) -> None:
        """Runs on the Qt main thread (queued connection). Accumulates model reply text for the pill."""
        kind = str(getattr(event, "kind", "") or "")
        data = getattr(event, "data", {}) or {}
        if kind in self._CAPTION_STOP_KINDS:
            self._hide_caption()
            return
        if not self.is_running:
            return
        if kind in self._CAPTION_RESET_KINDS:
            # New user turn / interruption: clear the previous reply caption straight away.
            self._hide_caption()
            return
        if kind != "transcript_model":
            return
        with self._lock:
            silent_until = self._silent_action_turn_until
            turn_muted = self._speech_turn_muted
            in_flight = self._actions_in_flight
            speak_on = self._speak_replies
            voice_caps_on = self._voice_captions_enabled
        # Keep spoken voice captions separate from on-screen annotations:
        # when voice TTS is active, hide spoken subtitles unless the user explicitly enabled Show voice captions.
        if (speak_on and not voice_caps_on) or turn_muted or in_flight > 0 or time.monotonic() < silent_until:
            self._hide_caption()
            return
        text = str(data.get("text") or "")
        transcript_id = str(data.get("transcript_id") or "")
        is_final = bool(data.get("final")) and not bool(data.get("interim"))
        if not text.strip() and not self._caption_buffer:
            return
        new_turn = False
        if self._caption_turn_done:
            # Previous model turn finished: a fresh chunk starts a fresh caption.
            new_turn = True
        elif transcript_id and self._caption_transcript_id and transcript_id != self._caption_transcript_id:
            new_turn = True
        widget = self._caption_widget
        if widget is not None and hasattr(widget, "isVisible") and not widget.isVisible() and self._caption_buffer:
            new_turn = True  # caption already faded away
        if new_turn:
            self._reset_caption_buffer()
        if transcript_id:
            self._caption_transcript_id = transcript_id
        # Same rule as the Live panel: a final event carrying the whole utterance replaces the
        # streamed text; delta chunks are appended with their edge spaces intact.
        if is_final and text.strip():
            self._caption_buffer = text
        else:
            self._caption_buffer = self._caption_buffer + text
        self._caption_turn_done = is_final
        # Voice captions stay plain single-block bottom-center subtitles (never hijacked into anchored screen write-up blocks)
        shown = " ".join(self._caption_buffer.split())
        if not shown:
            return
        if self._is_routine_action_chatter(shown):
            return
        widget = self._ensure_caption()
        if widget is not None and hasattr(widget, "show_caption"):
            cstyle = self.annotation_state.contrast_for_point(0, 0, norm_x=0.5, norm_y=0.90)
            try:
                widget.show_caption(shown, anchor_rect=None, contrast_style=cstyle)
            except TypeError:
                try:
                    widget.show_caption(shown, anchor_rect=None)
                except TypeError:
                    widget.show_caption(shown)
            except Exception as exc:
                logger.debug("Live caption update failed: %s", exc)

    # ------------------------------------------------------------------
    # Slice 3: drawn agent cursor, Background-mode pointer delivery, keyboard monitor
    # ------------------------------------------------------------------

    @staticmethod
    def _cursor_target_for(tool: str, mapped_args: Mapping[str, Any]) -> Optional[tuple[int, int]]:
        if tool in _DRAG_TOOLS:
            x, y = mapped_args.get("from_x"), mapped_args.get("from_y")
        elif tool in _POINTER_TOOLS:
            x, y = mapped_args.get("x"), mapped_args.get("y")
        else:
            return None
        try:
            if x is None or y is None:
                return None
            return (int(x), int(y))
        except (TypeError, ValueError):
            return None

    def _get_background_input(self) -> Any:
        if self._background_input is None and self._background_input_default:
            try:
                from distr.core.agent.services.live.background_input import MacBackgroundInput
                self._background_input = MacBackgroundInput()
            except Exception:
                self._background_input_default = False
        return self._background_input

    def _try_background_pointer_action(self, tool: str, mapped_args: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        """Deliver click/drag/scroll without moving the real pointer; failure requires explicit approval before using foreground input."""
        # Only replace the real sidecar path; injected test executors keep their own behaviour.
        if self._tool_executor is not None and self._background_input is None:
            return None
        bg = self._get_background_input()
        if bg is None:
            return None
        try:
            if tool in _CLICK_TOOLS:
                pt = self._cursor_target_for(tool, mapped_args)
                if pt is None:
                    return None
                act = str(mapped_args.get("action") or tool).strip().lower()
                res = bg.click(pt[0], pt[1], act if act in _CLICK_TOOLS else tool)
            elif tool in _DRAG_TOOLS:
                fx, fy = mapped_args.get("from_x"), mapped_args.get("from_y")
                tx, ty = mapped_args.get("to_x"), mapped_args.get("to_y")
                if None in (fx, fy, tx, ty):
                    return None
                res = bg.drag(int(fx), int(fy), int(tx), int(ty))
            elif tool in _SCROLL_TOOLS:
                x, y = mapped_args.get("x"), mapped_args.get("y")
                res = bg.scroll(
                    int(x) if x is not None else None,
                    int(y) if y is not None else None,
                    str(mapped_args.get("direction") or "down"),
                    int(mapped_args.get("amount") or 3),
                )
            else:
                return None
        except Exception as exc:
            res = {"ok": False, "via": "error", "error": str(exc)}
        self.background_click_log.append({"tool": tool, **dict(res or {})})
        return res

    def _agent_acting(self) -> bool:
        return self._agent_acting_count > 0

    def _agent_keyboard_is_busy(self) -> bool:
        if self._agent_keyboard_busy:
            return True
        return (time.monotonic() - self._agent_keyboard_done_t) <= _AGENT_KEYBOARD_GRACE_S and self._agent_keyboard_done_t > 0

    def _start_keyboard_monitor(self) -> None:
        if self._keyboard_monitor is not None:
            return
        try:
            if self._keyboard_monitor_factory is not None:
                mon = self._keyboard_monitor_factory()
            else:
                from distr.core.agent.services.live.input_monitor import LiveKeyboardMonitor
                mon = LiveKeyboardMonitor(
                    on_double_escape=lambda: self._keyboard_signal.emit("double_escape"),
                    on_user_key=lambda reason: self._keyboard_signal.emit(reason),
                    agent_keyboard_busy=self._agent_keyboard_is_busy,
                    agent_acting=self._agent_acting,
                    on_jank_tag=lambda sev: self._keyboard_signal.emit(f"jank:{sev}"),
                )
            if hasattr(mon, "start"):
                mon.start()
            self._keyboard_monitor = mon
        except Exception as exc:
            logger.debug("Live keyboard monitor unavailable: %s", exc)
            self._keyboard_monitor = None

    def _stop_keyboard_monitor(self) -> None:
        mon = self._keyboard_monitor
        self._keyboard_monitor = None
        if mon is not None and hasattr(mon, "stop"):
            try:
                mon.stop()
            except Exception:
                pass

    def _on_keyboard_signal(self, kind: str) -> None:
        if kind.startswith("jank:"):
            sev = kind.split(":", 1)[1].strip().lower()
            self.tag_jank(severity=sev, expected_instead="Tagged live via hotkey")
            return
        if kind == "double_escape":
            self.stop("double_escape")
            self._dispatch_event(LiveDuplexEvent("emergency_stop", {"reason": "double_escape"}))
        else:
            self.interrupt(reason=kind)
            self._dispatch_event(LiveDuplexEvent("action_interrupted", {"name": "desktop", "reason": kind}))

    def _read_pointer_pos(self) -> Optional[tuple[int, int]]:
        if self._pointer_pos_fn is not None:
            try:
                return self._pointer_pos_fn()
            except Exception:
                return None
        try:
            pt = QtGui.QCursor.pos()
            return (int(pt.x()), int(pt.y()))
        except Exception:
            return None

    def _note_injected_target(self, tool: str, mapped_args: Mapping[str, Any]) -> None:
        """Tell MouseYieldMonitor where DecisionsAI itself is about to move the pointer."""
        if tool in _DRAG_TOOLS:
            x, y = mapped_args.get("to_x"), mapped_args.get("to_y")
        else:
            x, y = mapped_args.get("x"), mapped_args.get("y")
        try:
            if x is None or y is None:
                return None
            pt = (int(x), int(y))
            self.mouse_yield.note_injected_move(*pt)
            return pt
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _distance_to_segment(pt, a, b) -> float:
        (px, py), (ax, ay), (bx, by) = pt, a, b
        dx, dy = bx - ax, by - ay
        seg_len2 = dx * dx + dy * dy
        t = 0.0 if seg_len2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len2))
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

    def _is_agent_pointer_position(self, pos, path) -> bool:
        """True when pos is where the agent's own pointer action would put the pointer.

        Injected clicks/scrolls jump straight to the target, so only the start point and
        the target count. Drags travel along the straight line, so the whole segment counts.
        Anything else while the agent acts is the user moving the mouse.
        """
        start, target = path
        tol = self.mouse_yield.threshold_px
        if self._agent_pointer_tool in _DRAG_TOOLS:
            return self._distance_to_segment(pos, start, target) <= tol
        return math.hypot(pos[0] - start[0], pos[1] - start[1]) <= tol or math.hypot(
            pos[0] - target[0], pos[1] - target[1]
        ) <= tol

    def _is_live_driven_position(self, pos: tuple[int, int]) -> bool:
        tol = self.mouse_yield.threshold_px
        expected = self._agent_expected_xy
        if expected is not None and math.hypot(pos[0] - expected[0], pos[1] - expected[1]) <= tol:
            return True
        seg = self._agent_drag_segment
        if seg is not None and self._distance_to_segment(pos, seg[0], seg[1]) <= tol:
            return True
        path = self._agent_pointer_path
        if path is not None:
            return self._is_agent_pointer_position(pos, path)
        return expected is None and seg is None

    def _poll_pointer(self) -> None:
        pos = self._read_pointer_pos()
        if self._agent_pointer_busy:
            # While Live acts, the real pointer is where Live itself put it: on its glide
            # (expected position), on a drag segment, or still at the start / on the target.
            # Anything else is the user taking over and still yields.
            if pos is None:
                return
            if self._is_live_driven_position(pos):
                self.mouse_yield.note_injected_move(pos[0], pos[1])
                return
            self._agent_pointer_busy = False
            self._agent_pointer_path = None
            # fall through to normal observation below
        if self._agent_pointer_done:
            # Agent action finished: rebase on the real pointer position.
            self._agent_pointer_done = False
            self._agent_pointer_path = None
            self.mouse_yield.reset(current_xy=pos)
            return
        if not self._agent_acting():
            return
        holder = desktop_acting_lease.current_holder()
        if holder is None or holder.owner != "live-desktop":
            return
        if pos is None:
            return
        self.mouse_yield.observe_pointer(pos[0], pos[1])

    def _on_physical_mouse_yield(self, reason: str) -> None:
        self.interrupt(reason=reason)
        self._dispatch_event(LiveDuplexEvent("action_interrupted", {"name": "desktop", "reason": reason}))

    def _dispatch_event(self, event: LiveDuplexEvent) -> None:
        kind = str(getattr(event, "kind", "") or "")
        if kind == "barge_in":
            self._tab_intent = ""
            self._speech_parts.clear()
            with self._lock:
                self._actions_in_flight = 0
                self._speech_turn_muted = False
                self._model_turn_buffer = ""
        elif kind == "tool_call":
            with self._lock:
                self._actions_in_flight += 1
                self._total_tool_calls_seen += 1
                self._turn_tool_calls_seen += 1
                self._speech_turn_muted = False
                self._model_turn_buffer = ""
        elif kind == "action_executed":
            ev_data = event.data or {}
            res_payload = ev_data.get("result")
            with self._lock:
                self._actions_in_flight = max(0, self._actions_in_flight - 1)
                if isinstance(res_payload, Mapping):
                    if isinstance(res_payload.get("verifier"), Mapping):
                        self._latest_verifier_result = dict(res_payload["verifier"])
                    elif "state_changed" in res_payload and "goal_verified" in res_payload:
                        self._latest_verifier_result = {
                            "state_changed": bool(res_payload.get("state_changed")),
                            "goal_verified": bool(res_payload.get("goal_verified")),
                            "detail": str(res_payload.get("detail") or ""),
                        }
            if self._sync_with_active_chat:
                self._turn_memory_buffer.note_action(
                    summarize_live_tool_action(
                        str(ev_data.get("name") or ""),
                        ev_data.get("args") if isinstance(ev_data.get("args"), Mapping) else None,
                        res_payload if isinstance(res_payload, Mapping) else None,
                        status="executed",
                    )
                )
        elif kind == "action_interrupted":
            ev_data = event.data or {}
            with self._lock:
                self._actions_in_flight = max(0, self._actions_in_flight - 1)
                self._speech_turn_muted = False
                self._model_turn_buffer = ""
            if self._sync_with_active_chat:
                self._turn_memory_buffer.note_action(
                    summarize_live_tool_action(
                        str(ev_data.get("name") or "desktop"),
                        ev_data.get("args") if isinstance(ev_data.get("args"), Mapping) else None,
                        status="interrupted",
                        reason=str(ev_data.get("reason") or "interrupted"),
                    )
                )

        if kind == "transcript_user" and not event.data.get("interim"):
            text = str(event.data.get("text") or "")
            if event.data.get("final"):
                full = " ".join(" ".join(self._speech_parts + [text]).split())
                self._tab_intent = ""
                self._tab_browser = ""
                self._speech_parts.clear()
                if full and not is_phatic_non_goal_utterance(full):
                    with self._lock:
                        self._latest_verifier_result = None
                        self._turn_tool_calls_seen = 0
                        self._speech_turn_muted = False
                        self._silent_action_turn_until = 0.0
                        self._model_turn_buffer = ""
                    self._try_fire_instant_reflex(full)
                if full and self._sync_with_active_chat:
                    prior_turn = self._turn_memory_buffer.note_user_final(full)
                    if prior_turn is not None:
                        self._deliver_flushed_live_turn(prior_turn)
                rec = self._recorder
                if rec is not None and full:
                    if not rec.goal_locked and rec._step_counter == 0 and not is_phatic_non_goal_utterance(full):
                        det_goal = RunGoal.from_input(full, allow_desktop_control=rec.allow_desktop_control)
                        needs_llm_fallback = (
                            det_goal.verb == "collaborate"
                            and (self._goal_llm_caller is not None or self._allow_network_llm_gates)
                        )
                        if needs_llm_fallback:
                            with self._lock:
                                self._pending_goal_utterance = full
                                loop = self._loop
                            rec.note_user_transcript(full, final=True, lock_goal_on_final=False)
                            if loop is not None and not loop.is_closed():
                                try:
                                    asyncio.run_coroutine_threadsafe(
                                        self._ensure_goal_locked_async(rec, rec.allow_desktop_control),
                                        loop,
                                    )
                                except RuntimeError:
                                    pass
                        else:
                            rec.note_user_transcript(full, final=True, lock_goal_on_final=True)
                    elif rec._step_counter > 0 and not is_phatic_non_goal_utterance(full) and len(full.split()) >= 2:
                        # Multi-turn Basejump Live: refresh RunGoal when the user issues a new
                        # substantive spoken follow-up ("open that email", "go back to inbox")
                        # so valid follow-up actions are not misclassified as target_drift.
                        new_goal = RunGoal.from_input(full, allow_desktop_control=rec.allow_desktop_control)
                        if hasattr(rec, "update_goal"):
                            rec.update_goal(new_goal, locked=True)
                        rec.note_user_transcript(full, final=True, lock_goal_on_final=False)
                    else:
                        rec.note_user_transcript(full, final=True, lock_goal_on_final=False)
            else:
                self._speech_parts.append(text)
                partial_utt = " ".join(self._speech_parts)
                if self._recorder is not None:
                    self._recorder.note_user_transcript(partial_utt, final=False)
                self._schedule_speculative_preground(partial_utt)
        elif kind == "transcript_model" and not event.data.get("interim"):
            raw_m_text = str(event.data.get("text") or "")
            is_m_final = bool(event.data.get("final"))
            with self._lock:
                if is_m_final and raw_m_text.strip():
                    candidate_utt = " ".join(raw_m_text.split())
                    self._model_turn_buffer = ""
                else:
                    self._model_turn_buffer = self._model_turn_buffer + raw_m_text
                    candidate_utt = " ".join(self._model_turn_buffer.split())
                    if is_m_final:
                        self._model_turn_buffer = ""
                in_flight = self._actions_in_flight
                turn_tools = self._turn_tool_calls_seen
                verif = dict(self._latest_verifier_result) if isinstance(self._latest_verifier_result, Mapping) else None
                verifier_gate_on = self._mandatory_verifier_enabled
                already_muted = self._speech_turn_muted

            requires_verifier = verifier_gate_on and (in_flight > 0 or turn_tools > 0)
            can_claim = (
                not requires_verifier
                or (
                    in_flight == 0
                    and verif is not None
                    and bool(verif.get("state_changed")) is True
                    and bool(verif.get("goal_verified")) is True
                )
            )
            if not can_claim and candidate_utt:
                is_claim, claim_pat = is_spoken_success_claim(candidate_utt)
                if is_claim or already_muted:
                    if in_flight > 0 or verif is None:
                        block_reason = "before_verifier_result"
                    elif not bool(verif.get("state_changed")):
                        block_reason = "state_changed_false"
                    else:
                        block_reason = "goal_verified_false"
                    with self._lock:
                        self._speech_turn_muted = not is_m_final
                        if is_m_final:
                            self._model_turn_buffer = ""
                    self._flush_audio_sink()
                    self._queue_caption_event(LiveDuplexEvent("barge_in", {"source": "speech_gate_blocked"}))
                    show_cap = getattr(self, "show_status_caption", None)
                    if callable(show_cap) and is_claim:
                        try:
                            cap_msg = "Verifying step..." if block_reason == "before_verifier_result" else "Retrying target..."
                            show_cap(cap_msg)
                        except Exception:
                            pass
                    st_chg = verif.get("state_changed") if verif is not None else None
                    g_ver = verif.get("goal_verified") if verif is not None else None
                    if is_claim and self._recorder is not None:
                        self._recorder.note_blocked_speech(
                            candidate_utt,
                            reason=block_reason,
                            matched_pattern=claim_pat,
                            state_changed=st_chg,
                            goal_verified=g_ver,
                        )
                    if is_claim and self._history is not None:
                        self._history.record(
                            "speech_blocked",
                            text=candidate_utt,
                            reason=block_reason,
                            state_changed=st_chg,
                            goal_verified=g_ver,
                        )
                    if is_claim:
                        blocked_ev = LiveDuplexEvent(
                            "speech_blocked",
                            {
                                "text": candidate_utt,
                                "reason": block_reason,
                                "pattern": claim_pat,
                                "state_changed": st_chg,
                                "goal_verified": g_ver,
                            },
                        )
                        try:
                            self.event_received.emit(blocked_ev)
                        except RuntimeError:
                            pass
                    return

            if self._recorder is not None:
                self._recorder.note_agent_transcript(
                    raw_m_text,
                    final=is_m_final,
                )
            # Suppress redundant pre-action / in-progress narration from BOTH native audio and Agent TTS
            if candidate_utt and self._is_routine_action_chatter(candidate_utt):
                with self._lock:
                    self._speech_turn_muted = not is_m_final
                self._flush_audio_sink()
            elif (
                self._speak_replies
                and self._tts_route_agent
                and time.monotonic() >= self._silent_action_turn_until
            ):
                for clause in self._agent_tts_streamer.feed(raw_m_text, final=is_m_final):
                    if not self._is_routine_action_chatter(clause):
                        self._speak_via_agent_tts(clause)
            if self._sync_with_active_chat:
                self._turn_memory_buffer.note_model_transcript(
                    raw_m_text,
                    final=is_m_final,
                    transcript_id=str(event.data.get("transcript_id") or ""),
                )
        elif kind == "action_blocked":
            b_reason_raw = str((event.data or {}).get("reason") or "action_blocked")
            in_executor_block = b_reason_raw in (
                "goal_gate_refused",
                "goal_gate_retry_loop_halted",
                "pointer_confinement_rejected",
            )
            with self._lock:
                if not in_executor_block:
                    self._actions_in_flight = max(0, self._actions_in_flight - 1)
                self._latest_verifier_result = {
                    "state_changed": False,
                    "goal_verified": False,
                    "visual_changed": False,
                    "detail": b_reason_raw,
                }
            if self._sync_with_active_chat:
                ev_b_data = event.data or {}
                self._turn_memory_buffer.note_action(
                    summarize_live_tool_action(
                        str(ev_b_data.get("name") or "action"),
                        ev_b_data.get("args") if isinstance(ev_b_data.get("args"), Mapping) else None,
                        status="blocked",
                        reason=b_reason_raw,
                    )
                )
            if self._recorder is not None:
                # Record SafetyGate denials / confirm-denials that occur before tool_executor is entered
                rec = self._recorder
                if rec._current_step_index is None:
                    b_name = str(event.data.get("name") or "unknown")
                    b_reason = str(event.data.get("reason") or "blocked")
                    b_decision = str(event.data.get("decision") or "")
                    raw_b_args = event.data.get("args")
                    b_args = dict(raw_b_args) if isinstance(raw_b_args, Mapping) else {}
                    b_target_label = str(
                        b_args.get("target") or b_args.get("keys") or b_args.get("label") or ""
                    ).strip()
                    is_confirm_deny = (
                        b_decision == "confirm_denied"
                        or "confirm" in b_reason.lower()
                        or b_reason == "foreground_once"
                    )
                    try:
                        bh = rec.begin_step(b_name, {**b_args, "blocked_reason": b_reason})
                        rec.finish_step(
                            bh,
                            result={
                                "ok": False,
                                "error": b_reason,
                                "decision": "confirm_denied" if is_confirm_deny else "deny",
                                "state_changed": False,
                                "goal_verified": False,
                                "detail": f"Blocked before execution: {b_reason}",
                            },
                            chosen_target_name=b_target_label,
                            selector_or_tree_path=(
                                f"keys:{b_args.get('keys')}" if b_args.get("keys") else ""
                            ),
                            targeting_source="fallback",
                            target_match_status="missing",
                            agent_behavior="asked" if is_confirm_deny else "stopped",
                            guessed_on_ambiguity=False,
                        )
                    except Exception:
                        logger.debug("BaseJumpRunRecorder blocked step log skipped", exc_info=True)
        if self._history and kind in ("transcript_user", "transcript_model", "action_blocked", "action_interrupted"):
            data = event.data or {}
            self._history.record(kind, **{k: data[k] for k in ("text", "final", "interim", "transcript_id", "name", "reason") if k in data})
        if kind == "audio":
            pcm = (getattr(event, "data", {}) or {}).get("pcm") or b""
            if not self._speak_replies or self._tts_route_agent:
                pcm = b""  # silent default or routed via Agent TTS provider
            with self._lock:
                sink = self._audio_sink
                muted = (
                    self._speech_turn_muted
                    or time.monotonic() < self._silent_action_turn_until
                    or (self._mandatory_verifier_enabled and self._actions_in_flight > 0)
                )
            if muted:
                pcm = b""
            if pcm and sink is not None and hasattr(sink, "write"):
                try:
                    sink.write(pcm)
                except Exception:
                    pass
                sr = int((getattr(event, "data", {}) or {}).get("sample_rate") or OUT_RATE_HZ)
                self._feed_native_tts_lip_sync(pcm, sample_rate=sr)
        elif kind in ("barge_in", "action_interrupted"):
            self._flush_audio_sink()
            self._agent_tts_streamer.reset()
            self._interrupt_agent_tts()
            self._cancel_pending_confirmation()
        elif kind in ("turn_complete", "socket_turn_closed"):
            with self._lock:
                busy_actions = self._actions_in_flight
            if busy_actions == 0 or kind == "socket_turn_closed":
                self._flush_and_sync_live_turn(reason=kind)
        elif kind in self._CAPTION_STOP_KINDS:
            self._flush_and_sync_live_turn(reason=kind)
        self._queue_caption_event(event)
        try:
            self.event_received.emit(event)
        except RuntimeError:
            pass
