"""Opt-in duplex desktop session with optional desktop control and visual responses.

The caller owns device access, permissions, and model/provider selection.
Desktop control is strictly opt-in (``allow_desktop_control=True``), gated by
``SafetyGate`` and ``desktop_acting_lease``, and immediately cancelled on
user interruption (barge-in), voice Stop, pinned display loss, or Stop.
"""

from __future__ import annotations

from array import array
import asyncio
from collections import deque
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping, Sequence
import inspect
import json
import logging
import math
import re
import sys
import threading
import time
from typing import Any

from distr.core.capture.live_frames import DisplayUnavailableError, LiveFrames
from distr.core.cost_ledger.pricing import estimate_live_socket_cost_usd
from distr.core.safety.acting_lease import ActingLeaseError, desktop_acting_lease
from distr.core.safety.commands import Command
from distr.core.safety.computer_gate import GateVerdict, SafetyGate
from distr.gui.copilot_overlay import CopilotAnnotationState
from .gemini_live_duplex import LiveDuplexEvent, ZERO_PCM_100MS

logger = logging.getLogger(__name__)

_VISUAL_ONLY_TOOLS = frozenset({"annotate_screen", "clear_annotations", "find", "check"})
_MUTATING_DESKTOP_TOOLS = frozenset(
    {"act", "select_browser_tab", "click", "drag", "type_text", "press_keys", "scroll", "launch_app", "focus_window"}
)
DEFAULT_SPEECH_RMS_THRESHOLD = 120.0
_PREROLL_MAX_BYTES = 9600  # 300 ms of 16 kHz mono s16le
_STRIPPED_WIRE_TREE_KEYS = frozenset({"ax_tree", "raw_tree", "window_tree", "serialized_tree", "elements", "tree_path", "selector_or_tree_path", "grid_bbox"})
_KEPT_WIRE_VERIFIER_KEYS = frozenset({"state_changed", "goal_verified", "next_step"})


def _is_explicit_correction_utterance(text: str) -> bool:
    """Return True only when the user explicitly says stop/cancel/no/wait to abort an active step."""
    clean = " ".join(str(text or "").strip().lower().split())
    if not clean:
        return False
    return bool(
        re.match(
            r"^(?:no(?:\b|[.,!])|not\s+that\b|stop(?:\b|[.,!])|cancel(?:\b|[.,!])|"
            r"wait(?:\b|[.,!])|hold\s+on\b|don'?t\b|never\s*mind\b|abort\b)",
            clean,
        )
    )


def _should_barge_in_cancel_action(event: LiveDuplexEvent) -> bool:
    """Only cancel in-flight desktop actions on explicit barge-in, never on ambient/phatic speech onset."""
    data = event.data if isinstance(event.data, Mapping) else {}
    source = str(data.get("source") or "").strip().lower()
    if source in {
        "user_transcript_start",
        "output.interrupted",
        "speech_gate_blocked",
        "routine_action_done",
        "instant_reflex",
    }:
        return False
    return True


def compact_live_tool_result(result: Any) -> Any:
    """Compact a live desktop tool result for wire transmission without losing gate/verifier signals.

    Guarantees zero serialized AX tree dump is attached to any live turn while keeping
    full uncompacted provenance in BaseJumpRunRecorder.
    """
    if not isinstance(result, Mapping):
        return result
    out: dict[str, Any] = {}
    for k, v in result.items():
        ks = str(k)
        if ks in _STRIPPED_WIRE_TREE_KEYS:
            continue
        if ks == "verifier" and isinstance(v, Mapping):
            out["verifier"] = {vk: v[vk] for vk in _KEPT_WIRE_VERIFIER_KEYS if vk in v}
            continue
        if ks == "candidates" and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
            compacted_cands: list[Any] = []
            for cand in list(v)[:6]:
                if isinstance(cand, Mapping):
                    compacted_cands.append(
                        {
                            ck: cv
                            for ck, cv in cand.items()
                            if str(ck) not in _STRIPPED_WIRE_TREE_KEYS
                        }
                    )
                else:
                    compacted_cands.append(cand)
            out["candidates"] = compacted_cands
            continue
        out[ks] = v
    return out


def pcm16_rms(pcm: bytes) -> float:
    """Return RMS amplitude of little-endian 16-bit mono PCM audio."""
    n_bytes = len(pcm) - (len(pcm) % 2)
    if n_bytes <= 0:
        return 0.0
    samples = array("h")
    samples.frombytes(memoryview(pcm)[:n_bytes])
    if sys.byteorder != "little":
        samples.byteswap()
    n = len(samples)
    if n == 0:
        return 0.0
    sum_sq = 0
    for s in samples:
        sum_sq += s * s
    return math.sqrt(sum_sq / n)


def _merge_intervals(intervals: Sequence[tuple[float, float]], clamp_start: float, clamp_end: float) -> float:
    """Return total covered seconds of ``intervals`` clamped to ``[clamp_start, clamp_end]``."""
    if clamp_end <= clamp_start or not intervals:
        return 0.0
    clipped: list[tuple[float, float]] = []
    for a, b in intervals:
        s = max(clamp_start, float(a))
        e = min(clamp_end, float(b))
        if e > s:
            clipped.append((s, e))
    if not clipped:
        return 0.0
    clipped.sort(key=lambda pair: pair[0])
    total = 0.0
    cur_s, cur_e = clipped[0]
    for s, e in clipped[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    total += cur_e - cur_s
    return total


class LiveSocketMetricsTracker:
    """Thread-safe instrumentation of live socket open seconds, active I/O, and idle fraction."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._current_open_t: float | None = None
        self._current_intervals: list[tuple[float, float]] = []
        self._closed_open_seconds: float = 0.0
        self._closed_active_seconds: float = 0.0
        self.socket_open_count: int = 0
        self.active_audio_in_seconds: float = 0.0
        self.active_model_output_seconds: float = 0.0
        self.video_frames_sent: int = 0
        self.video_frames_skipped_unchanged: int = 0
        self.close_reasons: dict[str, int] = {}
        self.open_reasons: dict[str, int] = {}
        self.live_tokens_in: int = 0
        self.live_tokens_out: int = 0
        self.live_cache_read_tokens: int = 0
        self.live_provider_cost_usd: float = 0.0
        self.tool_output_tokens_sent: int = 0
        self.tool_output_Tokens_raw_before_compact: int = 0

    def now(self) -> float:
        return float(self._clock())

    @property
    def is_socket_open(self) -> bool:
        with self._lock:
            return self._current_open_t is not None

    def note_socket_opened(self, *, reason: str = "connect") -> float:
        t = self.now()
        with self._lock:
            if self._current_open_t is None:
                self._current_open_t = t
                self._current_intervals = []
                self.socket_open_count += 1
                self.open_reasons[reason] = self.open_reasons.get(reason, 0) + 1
        return t

    def note_socket_closed(self, reason: str = "closed") -> float:
        t = self.now()
        with self._lock:
            if self._current_open_t is not None:
                span_s = max(0.0, t - self._current_open_t)
                active_s = _merge_intervals(self._current_intervals, self._current_open_t, t)
                self._closed_open_seconds += span_s
                self._closed_active_seconds += min(span_s, active_s)
                self._current_open_t = None
                self._current_intervals = []
                self.close_reasons[reason] = self.close_reasons.get(reason, 0) + 1
        return t

    def note_audio_in(self, byte_len: int, *, sample_rate: int = 16_000) -> None:
        if byte_len <= 0 or sample_rate <= 0:
            return
        dur = float(byte_len) / float(sample_rate * 2)
        t = self.now()
        with self._lock:
            if self._current_open_t is None:
                return
            self.active_audio_in_seconds += dur
            self._current_intervals.append((max(self._current_open_t, t - dur), t))

    def note_model_audio_out(self, byte_len: int, *, sample_rate: int = 24_000) -> None:
        if byte_len <= 0 or sample_rate <= 0:
            return
        dur = max(0.04, float(byte_len) / float(sample_rate * 2))
        t = self.now()
        with self._lock:
            if self._current_open_t is None:
                return
            self.active_model_output_seconds += dur
            self._current_intervals.append((max(self._current_open_t, t - dur), t))

    def note_model_event_out(self, *, window_s: float = 0.15) -> None:
        dur = max(0.02, float(window_s))
        t = self.now()
        with self._lock:
            if self._current_open_t is None:
                return
            self.active_model_output_seconds += dur
            self._current_intervals.append((max(self._current_open_t, t - dur), t))

    def note_video_frame_sent(self) -> None:
        with self._lock:
            self.video_frames_sent += 1

    def note_video_frame_skipped(self) -> None:
        with self._lock:
            self.video_frames_skipped_unchanged += 1

    def note_tool_output_sent(self, wire_payload: Any, *, raw_payload: Any = None) -> None:
        wire_txt = json.dumps(wire_payload, ensure_ascii=False) if not isinstance(wire_payload, str) else wire_payload
        raw_obj = wire_payload if raw_payload is None else raw_payload
        raw_txt = json.dumps(raw_obj, ensure_ascii=False) if not isinstance(raw_obj, str) else raw_obj
        wire_toks = max(1, math.ceil(len(wire_txt.encode("utf-8")) / 3.8)) if wire_txt else 0
        raw_toks = max(1, math.ceil(len(raw_txt.encode("utf-8")) / 3.8)) if raw_txt else 0
        with self._lock:
            self.tool_output_tokens_sent += wire_toks
            self.tool_output_Tokens_raw_before_compact += raw_toks

    def note_usage(self, usage_data: Mapping[str, Any] | None) -> None:
        if not isinstance(usage_data, Mapping):
            return
        with self._lock:
            self.live_tokens_in += max(0, int(usage_data.get("tokens_in") or 0))
            self.live_tokens_out += max(0, int(usage_data.get("tokens_out") or 0))
            self.live_cache_read_tokens += max(0, int(usage_data.get("cache_read_tokens") or 0))
            c = usage_data.get("cost_usd")
            if isinstance(c, (int, float)) and float(c) > 0:
                self.live_provider_cost_usd += float(c)

    def _totals_unlocked(self, now_t: float) -> tuple[float, float]:
        open_s = self._closed_open_seconds
        active_s = self._closed_active_seconds
        if self._current_open_t is not None:
            cur_span = max(0.0, now_t - self._current_open_t)
            cur_act = _merge_intervals(self._current_intervals, self._current_open_t, now_t)
            open_s += cur_span
            active_s += min(cur_span, cur_act)
        return open_s, min(open_s, active_s)

    @property
    def socket_open_seconds(self) -> float:
        t = self.now()
        with self._lock:
            open_s, _ = self._totals_unlocked(t)
            return open_s

    @property
    def active_socket_seconds(self) -> float:
        t = self.now()
        with self._lock:
            _, active_s = self._totals_unlocked(t)
            return active_s

    @property
    def socket_idle_seconds(self) -> float:
        t = self.now()
        with self._lock:
            open_s, active_s = self._totals_unlocked(t)
            return max(0.0, open_s - active_s)

    @property
    def socket_idle_fraction(self) -> float:
        t = self.now()
        with self._lock:
            open_s, active_s = self._totals_unlocked(t)
            if open_s <= 0.0:
                return 0.0
            return max(0.0, min(1.0, (open_s - active_s) / open_s))

    def to_dict(self, *, include_video: bool = True) -> dict[str, Any]:
        t = self.now()
        with self._lock:
            open_s, active_s = self._totals_unlocked(t)
            idle_s = max(0.0, open_s - active_s)
            idle_frac = (idle_s / open_s) if open_s > 0.0 else 0.0
            sock_cost = estimate_live_socket_cost_usd(socket_seconds=open_s, include_video=include_video)
            return {
                "socket_open": self._current_open_t is not None,
                "socket_open_count": self.socket_open_count,
                "socket_open_seconds": round(open_s, 6),
                "active_socket_seconds": round(active_s, 6),
                "socket_idle_seconds": round(idle_s, 6),
                "socket_idle_fraction": round(idle_frac, 6),
                "active_audio_in_seconds": round(self.active_audio_in_seconds, 6),
                "active_model_output_seconds": round(self.active_model_output_seconds, 6),
                "video_frames_sent": self.video_frames_sent,
                "video_frames_skipped_unchanged": self.video_frames_skipped_unchanged,
                "open_reasons": dict(self.open_reasons),
                "close_reasons": dict(self.close_reasons),
                "live_tokens_in": self.live_tokens_in,
                "live_tokens_out": self.live_tokens_out,
                "live_cache_read_tokens": self.live_cache_read_tokens,
                "tool_output_tokens_sent": self.tool_output_tokens_sent,
                "tool_output_tokens_uncompacted": self.tool_output_Tokens_raw_before_compact,
                "socket_cost_usd": round(sock_cost, 8),
            }


def _tool_call_to_command(name: str, args: Mapping[str, Any]) -> Command:
    """Map a live desktop tool call into a SafetyGate Command."""
    tool = (name or "").strip().lower()
    if tool == "act":
        lines = args.get("lines") if isinstance(args.get("lines"), Sequence) else ()
        return Command(verb="click", args=dict(args), raw="act " + "; ".join(str(x) for x in lines[:4]))
    if tool == "select_browser_tab":
        return Command(verb="click", args=dict(args), raw="click browser tab")
    if tool == "click":
        act = str(args.get("action") or "click").strip().lower()
        verb = act if act in ("click", "double_click", "right_click") else "click"
        return Command(verb=verb, args=dict(args), raw=f"{verb} {args.get('norm_x', 0)} {args.get('norm_y', 0)}")
    if tool == "drag":
        return Command(verb="drag", args=dict(args), raw="drag")
    if tool == "type_text":
        text = str(args.get("text") or "")
        return Command(verb="type", args={"text": text}, raw=f"type {text}")
    if tool == "press_keys":
        raw_keys = str(args.get("keys") or "")
        keys = [k.strip().lower() for k in raw_keys.replace("+", ",").split(",") if k.strip()]
        return Command(verb="press", args={"keys": keys}, raw=f"press {raw_keys}")
    if tool == "scroll":
        return Command(verb="scroll", args=dict(args), raw=f"scroll {args.get('direction', 'down')}")
    if tool == "launch_app":
        exe = str(args.get("executable") or "")
        return Command(verb="open", args={"text": exe}, raw=f"open {exe}")
    if tool == "focus_window":
        proc = str(args.get("process_name") or "")
        return Command(verb="focus", args={"process_name": proc}, raw=f"focus {proc}")
    if tool == "annotate_screen":
        return Command(verb="highlight", args=dict(args), raw=f"highlight {args.get('text', '')}")
    return Command(verb=tool or "unknown", args=dict(args), raw=tool or "unknown")


async def _invoke_maybe_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


async def run_live_desktop(
    session,
    *,
    session_factory: Callable[[], Any] | None = None,
    socket_lifecycle: str = "continuous",
    ptt_gated: bool = False,
    open_on_speech: bool = False,
    speech_rms_threshold: float = DEFAULT_SPEECH_RMS_THRESHOLD,
    ptt_active_fn: Callable[[], bool] | None = None,
    ptt_wake_event: asyncio.Event | None = None,
    turn_end_idle_s: float = 0.35,
    suspend_socket_on_slow_tool_s: float = 0.40,
    speak_replies: bool = True,
    deduplicate_static_frames: bool = True,
    compact_tool_results: bool = True,
    socket_metrics: LiveSocketMetricsTracker | None = None,
    budget_check_fn: Callable[[str], Mapping[str, Any] | None] | None = None,
    audio: AsyncIterable[bytes] | None = None,
    system_audio: AsyncIterable[bytes] | None = None,
    capture: Callable[[], Mapping[str, Any]] | None = None,
    on_event: Callable,
    interval: float = 1.0,
    pinned_display_id: int | str | None = None,
    pinned_display_ids: Sequence[int | str] | None = None,
    display_present: Callable[[int | str], bool] | None = None,
    allow_desktop_control: bool = False,
    allow_annotations: bool = True,
    tool_executor: Callable[[str, Mapping[str, Any]], Any] | None = None,
    safety_gate: SafetyGate | None = None,
    confirm_action: Callable[[str, Mapping[str, Any], GateVerdict], bool | Awaitable[bool]] | None = None,
    annotation_state: CopilotAnnotationState | None = None,
    display_bounds: Mapping[str, int] | None = None,
    interrupt_event: asyncio.Event | None = None,
    stop_signal: asyncio.Event | None = None,
    badge_preparer: Callable[[Any, Mapping[str, int] | None], Any] | None = None,
) -> LiveSocketMetricsTracker:
    """Run a fresh create_live_s2s_session result until stop, disconnect or cancellation.

    audio and optional system_audio yield 16 kHz mono PCM16. capture (e.g.
    partial(capture_live_screen, resolve_rects, display_id=...)) supplies a
    sidecar image plus secure_rects in image pixels (explicit [] means checked
    and none found). If pinned_display_id disappears (via display_present,
    DisplayUnavailableError, or a mismatched display_id in capture output),
    the session stops immediately and emits a ``display_lost`` event instead of
    silently falling back to another display.

    When ``allow_desktop_control`` is True, incoming ``tool_call`` events for
    desktop actions are evaluated through ``SafetyGate``, acquire
    ``desktop_acting_lease``, preview targets on ``annotation_state``, and
    execute through ``tool_executor`` (defaulting to
    ``execute_live_desktop_tool``). Any barge-in, ``interrupt_event``,
    ``stop_command``, ``stop_signal``, or ``display_lost`` cancels in-flight
    actions immediately and releases ``desktop_acting_lease``.
    """
    if interval < 1:
        raise ValueError("Screen sampling is limited to one frame per second")
    if audio is None and system_audio is None and capture is None:
        raise ValueError("At least one live source must be enabled")

    metrics = socket_metrics or LiveSocketMetricsTracker()
    is_turn_scoped = str(socket_lifecycle or "continuous").strip().lower() == "turn_scoped"
    frames = LiveFrames()
    ready = asyncio.Event()
    stop_event = asyncio.Event()
    opted_display_ids: tuple[str, ...] = tuple(
        str(d) for d in (pinned_display_ids if pinned_display_ids is not None else ([pinned_display_id] if pinned_display_id is not None else []))
    )
    gate = safety_gate or (SafetyGate(mode="drive", confirmations=True) if allow_desktop_control else None)
    active_action_task: asyncio.Task[None] | None = None
    active_action_name: str = ""
    action_queue: asyncio.Queue[tuple[Any, str, str, Mapping[str, Any]] | None] = asyncio.Queue()

    cur_session: Any = session if not is_turn_scoped else None
    initial_session_unused: Any = session if is_turn_scoped else None
    conn_lock = asyncio.Lock()
    prime_frame_lock = asyncio.Lock()
    primed_session_ids: set[int] = set()
    prefetched_turn_frames: dict[int, Any] = {}
    socket_open_evt = asyncio.Event()
    socket_ready_evt = asyncio.Event()
    conn_listen_task: asyncio.Task[None] | None = None
    closing_for_turn = False
    turn_model_responded = False
    turn_complete_seen = False
    last_user_activity_t = 0.0
    last_model_activity_t = 0.0
    confirm_in_progress = 0
    needs_initial_turn_frame = False
    ptt_audio_uncommitted = False
    last_sent_frame_sig: bytes | None = None
    budget_stop_triggered = False
    video_burst_requested = False

    async def _trigger_budget_stop(report: Mapping[str, Any]) -> None:
        nonlocal budget_stop_triggered
        if budget_stop_triggered:
            return
        budget_stop_triggered = True
        stop_payload = dict(report)
        await _cancel_active_action("budget_exceeded")
        if is_turn_scoped:
            await _close_active_socket("budget_exceeded")
        stop_event.set()
        action_queue.put_nowait(None)
        on_event(LiveDuplexEvent("budget_exceeded", stop_payload))

    def _compute_frame_sig(img: Any) -> bytes | None:
        if not deduplicate_static_frames or img is None:
            return None
        try:
            from distr.core.agent.services.live.live_control import WindowControl

            return WindowControl.signature_from_image(img)
        except Exception:
            return None

    def _frame_is_unchanged(prev_sig: bytes | None, new_sig: bytes | None) -> bool:
        if not deduplicate_static_frames or prev_sig is None or new_sig is None:
            return False
        try:
            from distr.core.agent.services.live.live_control import WindowControl

            return not WindowControl.visual_changed(prev_sig, new_sig)
        except Exception:
            return False

    def _request_video_burst(sess: Any = None) -> None:
        """Force the model's next frame to deliver the current screen (speech onset / user turn).

        A static screen otherwise sends zero frames after the first one (ChangeGate heartbeat
        frames are skipped as unchanged, and the session's idle scheduler suppresses them), so
        a spoken question arrived with no fresh video and the model replied that live video
        was off.  A burst pushes the current screen immediately, at zero extra cloud calls.
        """
        nonlocal video_burst_requested
        video_burst_requested = True
        targets = [sess] if sess is not None else [cur_session, session]
        for t in targets:
            fn = getattr(t, "trigger_video_burst", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    async def _await_ready_for_session(s: Any, *, ready_ev: asyncio.Event) -> None:
        if ready_ev.is_set():
            return
        has_real_ws = hasattr(s, "_ws")
        timeout_s = 15.0 if has_real_ws else 0.25
        try:
            await asyncio.wait_for(ready_ev.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            if has_real_ws:
                raise
            ready_ev.set()

    async def _send_frame_to_session(s: Any, image: Any, *, force: bool = False) -> bool:
        sender = getattr(s, "send_video_frame", None)
        if not callable(sender):
            return False
        try:
            params = inspect.signature(sender).parameters
            supports_force = "force" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            supports_force = False
        res = await (sender(image, force=force) if (force and supports_force) else sender(image))
        return res is not False

    async def _send_tool_result_on(s: Any, call_id: str, name: str, result: Any, *, is_error: bool = False) -> None:
        wire_res = compact_live_tool_result(result) if compact_tool_results else result
        metrics.note_tool_output_sent(wire_res, raw_payload=result)
        sender = getattr(s, "send_tool_result", None)
        if callable(sender):
            await sender(call_id, name, wire_res, is_error=is_error)

    def _tools_busy() -> bool:
        return (
            active_action_task is not None
            or not action_queue.empty()
            or confirm_in_progress > 0
        )

    async def _send_tool_result_for_origin(
        origin_s: Any,
        call_id: str,
        name: str,
        result: Any,
        *,
        is_error: bool = False,
    ) -> None:
        target_sess = cur_session if is_turn_scoped else session
        if (
            target_sess is not None
            and target_sess is origin_s
            and not getattr(target_sess, "_closed", False)
        ):
            await _send_tool_result_on(target_sess, call_id, name, result, is_error=is_error)

    async def _drain_queued_actions() -> None:
        while True:
            try:
                queued = action_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if queued is None:
                action_queue.task_done()
                continue
            q_origin, q_call_id, q_name, _ = queued
            try:
                await _send_tool_result_for_origin(
                    q_origin,
                    q_call_id,
                    (q_name or "").strip().lower(),
                    {"ok": False, "error": "interrupted"},
                    is_error=True,
                )
            except Exception:
                pass
            action_queue.task_done()

    async def _cancel_active_action(reason: str) -> None:
        nonlocal active_action_task, active_action_name
        await _drain_queued_actions()
        task = active_action_task
        name = active_action_name
        active_action_task = None
        active_action_name = ""
        desktop_acting_lease.force_release(reason=reason)
        if annotation_state is not None:
            annotation_state.clear(clear_backdrop=False)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            on_event(LiveDuplexEvent("action_interrupted", {"name": name, "reason": reason}))

    async def _listen_turn_connection(s: Any) -> None:
        nonlocal turn_model_responded, turn_complete_seen, last_model_activity_t, last_user_activity_t
        ended_terminally = False
        try:
            async for event in s.events():
                if closing_for_turn or s is not cur_session:
                    return
                if event.kind == "usage":
                    metrics.note_usage(event.data)
                elif event.kind == "audio":
                    pcm_out = (event.data or {}).get("pcm") or b""
                    if pcm_out:
                        metrics.note_model_audio_out(len(pcm_out))
                        last_model_activity_t = metrics.now()
                        turn_model_responded = True
                elif event.kind == "transcript_model":
                    txt_out = str((event.data or {}).get("text") or "")
                    if txt_out:
                        metrics.note_model_event_out()
                        last_model_activity_t = metrics.now()
                        turn_model_responded = True
                    if bool((event.data or {}).get("final")) and not bool((event.data or {}).get("interim")):
                        turn_model_responded = True
                        turn_complete_seen = True
                        last_model_activity_t = metrics.now()
                elif event.kind == "turn_complete":
                    turn_model_responded = True
                    turn_complete_seen = True
                    last_model_activity_t = metrics.now()
                elif event.kind == "transcript_user":
                    last_user_activity_t = metrics.now()
                    if bool((event.data or {}).get("final")):
                        _request_video_burst(s)
                    if _is_explicit_correction_utterance(str((event.data or {}).get("text") or "")):
                        await _cancel_active_action("user_correction")
                elif event.kind == "created":
                    socket_ready_evt.set()
                elif event.kind == "barge_in":
                    last_user_activity_t = metrics.now()
                    turn_complete_seen = False
                    if _should_barge_in_cancel_action(event):
                        await _cancel_active_action("live_barge_in")
                elif event.kind == "tool_call":
                    metrics.note_model_event_out()
                    last_model_activity_t = metrics.now()
                    turn_model_responded = True
                    turn_complete_seen = False
                    call_id = str(event.data.get("call_id") or "")
                    name = str(event.data.get("name") or "")
                    args = event.data.get("arguments") if isinstance(event.data.get("arguments"), Mapping) else {}
                    action_queue.put_nowait((s, call_id, name, args))
                on_event(event)
                if event.kind in {"stop_command", "error", "reconnect", "closed"}:
                    ended_terminally = True
                    await _cancel_active_action(f"live_{event.kind}")
                    stop_event.set()
                    action_queue.put_nowait(None)
                    return
        except asyncio.CancelledError:
            return
        if not closing_for_turn and s is cur_session and not ended_terminally and not stop_event.is_set():
            stop_event.set()
            action_queue.put_nowait(None)

    async def _ensure_socket_open(reason: str) -> Any:
        nonlocal cur_session, initial_session_unused, conn_listen_task, closing_for_turn
        nonlocal turn_model_responded, turn_complete_seen, last_user_activity_t, last_model_activity_t
        nonlocal needs_initial_turn_frame, last_sent_frame_sig
        async with conn_lock:
            if stop_event.is_set():
                return None
            if cur_session is not None and socket_open_evt.is_set():
                return cur_session
            if initial_session_unused is not None:
                s = initial_session_unused
                initial_session_unused = None
            elif callable(session_factory):
                s = session_factory()
            else:
                raise RuntimeError("turn_scoped socket lifecycle requires session_factory to open turn sockets")
            closing_for_turn = False
            turn_model_responded = False
            turn_complete_seen = False
            needs_initial_turn_frame = True
            last_sent_frame_sig = None
            socket_ready_evt.clear()
            prefetch_task: asyncio.Task[Any] | None = None
            if capture is not None:
                async def _prefetch_frame() -> Any:
                    try:
                        return await asyncio.to_thread(sample)
                    except Exception:
                        return None

                prefetch_task = asyncio.create_task(_prefetch_frame())
            try:
                await s.connect()
            except BaseException:
                if prefetch_task is not None and not prefetch_task.done():
                    prefetch_task.cancel()
                raise
            if prefetch_task is not None:
                try:
                    pre_img = await prefetch_task
                    if pre_img is not None:
                        prefetched_turn_frames[id(s)] = pre_img
                except Exception:
                    pass
            cur_session = s
            opened_t = metrics.note_socket_opened(reason=reason)
            last_user_activity_t = opened_t
            last_model_activity_t = opened_t
            socket_open_evt.set()
            conn_listen_task = asyncio.create_task(_listen_turn_connection(s))
            on_event(
                LiveDuplexEvent(
                    "socket_turn_opened",
                    {
                        "reason": reason,
                        "socket_open_count": metrics.socket_open_count,
                    },
                )
            )
            return s

    async def _close_active_socket(reason: str, *, extra: Mapping[str, Any] | None = None) -> bool:
        nonlocal cur_session, conn_listen_task, closing_for_turn, turn_complete_seen
        async with conn_lock:
            if cur_session is None:
                return False
            s = cur_session
            lt = conn_listen_task
            cur_session = None
            conn_listen_task = None
            closing_for_turn = True
            turn_complete_seen = False
            socket_open_evt.clear()
            socket_ready_evt.clear()
            primed_session_ids.discard(id(s))
            prefetched_turn_frames.pop(id(s), None)
            if lt is not None and lt is not asyncio.current_task() and not lt.done():
                lt.cancel()
                await asyncio.gather(lt, return_exceptions=True)
            try:
                await s.close()
            except Exception:
                pass
            metrics.note_socket_closed(reason)
            closing_for_turn = False
            if reason != "session_closed" and not stop_event.is_set():
                ev_kind = "socket_suspended" if reason == "slow_tool_wait" else "socket_turn_closed"
                payload: dict[str, Any] = {
                    "reason": reason,
                    "socket_open_seconds": round(metrics.socket_open_seconds, 6),
                    "socket_idle_seconds": round(metrics.socket_idle_seconds, 6),
                    "socket_idle_fraction": round(metrics.socket_idle_fraction, 6),
                    "socket_open_count": metrics.socket_open_count,
                }
                if extra:
                    payload.update(extra)
                on_event(LiveDuplexEvent(ev_kind, payload))
            return True

    def _map_preview_xy(args: Mapping[str, Any]) -> tuple[int, int]:
        nx = max(0.0, min(1.0, float(args.get("norm_x", 0.5))))
        ny = max(0.0, min(1.0, float(args.get("norm_y", 0.5))))
        if display_bounds:
            bx = int(display_bounds.get("x", 0))
            by = int(display_bounds.get("y", 0))
            bw = max(1, int(display_bounds.get("width", 1000)))
            bh = max(1, int(display_bounds.get("height", 1000)))
            return bx + round(nx * bw), by + round(ny * bh)
        return round(nx * 1000), round(ny * 1000)

    def sample():
        if opted_display_ids and display_present is not None:
            missing = [did for did in opted_display_ids if not display_present(did)]
            if missing:
                raise DisplayUnavailableError(f"Opted-in display {missing[0]!r} disconnected.")
        result = capture()
        if not isinstance(result, Mapping):
            return None
        if result.get("display_missing"):
            raise DisplayUnavailableError(f"Opted-in display {result.get('display_id') or opted_display_ids!r} disconnected.")
        if len(opted_display_ids) == 1:
            returned_id = result.get("display_id")
            if returned_id is not None and str(returned_id) != opted_display_ids[0]:
                raise DisplayUnavailableError(
                    f"Captured display {returned_id!r} does not match pinned display {opted_display_ids[0]!r}."
                )
        elif opted_display_ids:
            returned_ids = result.get("display_ids")
            if returned_ids is not None:
                ret_set = {str(x) for x in returned_ids}
                if ret_set != set(opted_display_ids):
                    raise DisplayUnavailableError(
                        f"Captured displays {sorted(ret_set)} do not match opted-in displays {sorted(opted_display_ids)}."
                    )
        if result.get("secure_rects") is None:
            return None
        prepared = frames.prepare(result, force=video_burst_requested)
        if prepared is not None and badge_preparer is not None:
            # Set-of-Mark (Pillar B): publish a local ScreenIndex for the clean frame
            # and return the same frame with numbered badges drawn on it.
            try:
                badged = badge_preparer(prepared, display_bounds)
                if badged is not None:
                    prepared = badged
            except Exception:
                logger.debug("badge_preparer skipped", exc_info=True)
        return prepared

    async def _prime_initial_turn_frame(s: Any) -> None:
        """Guarantee Frame #1 is sent on a newly opened turn socket BEFORE speech audio chunks."""
        nonlocal needs_initial_turn_frame, last_sent_frame_sig
        if capture is None or s is None or id(s) in primed_session_ids:
            return
        async with prime_frame_lock:
            if id(s) in primed_session_ids or cur_session is not s or stop_event.is_set():
                return
            primed_session_ids.add(id(s))
            image = prefetched_turn_frames.pop(id(s), None)
            if image is None:
                try:
                    image = await asyncio.to_thread(sample)
                except DisplayUnavailableError as exc:
                    await _cancel_active_action("display_lost")
                    on_event(
                        LiveDuplexEvent(
                            "display_lost",
                            {"display_id": pinned_display_id, "message": str(exc)},
                        )
                    )
                    stop_event.set()
                    action_queue.put_nowait(None)
                    return
            if image is not None and cur_session is s:
                if annotation_state is not None:
                    annotation_state.update_backdrop_frame(image, display_bounds=display_bounds)
                needs_initial_turn_frame = False
                new_sig = await asyncio.to_thread(_compute_frame_sig, image)
                if await _send_frame_to_session(s, image, force=True):
                    last_sent_frame_sig = new_sig
                    metrics.note_video_frame_sent()

    async def _execute_tool_call(origin_session: Any, call_id: str, name: str, args: Mapping[str, Any]) -> None:
        nonlocal confirm_in_progress, budget_stop_triggered, last_sent_frame_sig
        tool = (name or "").strip().lower()
        is_visual = tool in _VISUAL_ONLY_TOOLS
        is_mutating = tool in _MUTATING_DESKTOP_TOOLS

        if callable(budget_check_fn):
            pre_budget = budget_check_fn("before_step")
            if isinstance(pre_budget, Mapping) and pre_budget.get("stopped"):
                err_res = {
                    "ok": False,
                    "error": str(pre_budget.get("reason") or "Per-run budget reached."),
                    "budget_exceeded": True,
                    "budget_stop": dict(pre_budget),
                }
                await _send_tool_result_for_origin(origin_session, call_id, tool, err_res, is_error=True)
                if not budget_stop_triggered:
                    budget_stop_triggered = True
                    await _drain_queued_actions()
                    if is_turn_scoped:
                        await _close_active_socket("budget_exceeded")
                    stop_event.set()
                    action_queue.put_nowait(None)
                    on_event(LiveDuplexEvent("budget_exceeded", dict(pre_budget)))
                return

        if is_visual and not allow_annotations:
            result = {"ok": False, "error": "annotations_disabled", "decision": "deny"}
            on_event(
                LiveDuplexEvent(
                    "action_blocked",
                    {"name": tool, "reason": "annotations_disabled", "decision": "deny", "args": dict(args)},
                )
            )
            await _send_tool_result_for_origin(origin_session, call_id, tool, result, is_error=True)
            return

        if not is_visual and not allow_desktop_control:
            result = {"ok": False, "error": "desktop_control_disabled", "decision": "deny"}
            on_event(
                LiveDuplexEvent(
                    "action_blocked",
                    {"name": tool, "reason": "desktop_control_disabled", "decision": "deny", "args": dict(args)},
                )
            )
            await _send_tool_result_for_origin(origin_session, call_id, tool, result, is_error=True)
            return

        if is_mutating and opted_display_ids and display_present is not None:
            missing = [did for did in opted_display_ids if not display_present(did)]
            if missing:
                result = {"ok": False, "error": "pinned_display_disconnected", "missing_displays": missing}
                on_event(
                    LiveDuplexEvent(
                        "display_lost",
                        {
                            "display_id": missing[0],
                            "missing_displays": missing,
                            "message": f"Opted-in display {missing[0]!r} disconnected before action {tool}.",
                        },
                    )
                )
                stop_event.set()
                await _send_tool_result_for_origin(origin_session, call_id, tool, result, is_error=True)
                return

        if is_mutating and gate is not None:
            cmd = _tool_call_to_command(tool, args)
            if annotation_state is not None and "norm_x" in args and "norm_y" in args:
                px, py = _map_preview_xy(args)
                annotation_state.show_target_preview(px, py, label=tool)
            verdict = await gate.evaluate(cmd)
            if verdict.decision == "deny":
                if annotation_state is not None:
                    annotation_state.clear(clear_backdrop=False)
                result = {"ok": False, "error": verdict.reason, "decision": "deny"}
                on_event(
                    LiveDuplexEvent(
                        "action_blocked",
                        {"name": tool, "reason": verdict.reason, "decision": "deny", "args": dict(args)},
                    )
                )
                await _send_tool_result_for_origin(origin_session, call_id, tool, result, is_error=True)
                return
            if verdict.decision == "confirm":
                approved = False
                if confirm_action is not None:
                    confirm_in_progress += 1
                    try:
                        approved = bool(await _invoke_maybe_async(confirm_action, tool, args, verdict))
                    finally:
                        confirm_in_progress = max(0, confirm_in_progress - 1)
                if not approved:
                    if annotation_state is not None:
                        annotation_state.clear(clear_backdrop=False)
                    result = {"ok": False, "error": verdict.reason, "decision": "confirm_denied"}
                    on_event(
                        LiveDuplexEvent(
                            "action_blocked",
                            {"name": tool, "reason": verdict.reason, "decision": "confirm_denied", "args": dict(args)},
                        )
                    )
                    await _send_tool_result_for_origin(origin_session, call_id, tool, result, is_error=True)
                    return

        executor = tool_executor
        if executor is None:
            from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

            def _default_exec(t_name: str, t_args: Mapping[str, Any]) -> Any:
                return execute_live_desktop_tool(t_name, dict(t_args))

            executor = _default_exec

        lease_token = None
        if is_mutating:
            try:
                holder = desktop_acting_lease.acquire("live-desktop", task_label=f"live:{tool}")
                lease_token = holder.token
            except ActingLeaseError as exc:
                result = {"ok": False, "error": str(exc)}
                on_event(LiveDuplexEvent("action_blocked", {"name": tool, "reason": "acting_lease_busy", "args": dict(args)}))
                await _send_tool_result_for_origin(origin_session, call_id, tool, result, is_error=True)
                return

        slow_closer_task: asyncio.Task[None] | None = None
        can_suspend_slow_tool = (
            is_turn_scoped
            and callable(session_factory)
            and suspend_socket_on_slow_tool_s is not None
            and float(suspend_socket_on_slow_tool_s) > 0.0
        )
        if can_suspend_slow_tool:
            async def _slow_wait_closer() -> None:
                await asyncio.sleep(float(suspend_socket_on_slow_tool_s))
                is_ptt_now = bool(ptt_active_fn()) if callable(ptt_active_fn) else False
                if not is_ptt_now and confirm_in_progress == 0 and not stop_event.is_set():
                    await _close_active_socket("slow_tool_wait", extra={"tool": tool})

            slow_closer_task = asyncio.create_task(_slow_wait_closer())

        try:
            executor_handles_annotations = bool(getattr(executor, "_handles_annotations", False))
            if is_visual and annotation_state is not None and not executor_handles_annotations:
                if tool == "clear_annotations":
                    annotation_state.clear(clear_backdrop=False)
                elif tool == "annotate_screen" and not str(args.get("target") or "").strip():
                    px, py = _map_preview_xy(args)
                    sem_color = str(args.get("color") or "#22d3ee")
                    kind = str(args.get("kind") or "label").strip().lower()
                    bw_total = int(display_bounds.get("width", 1280)) if display_bounds else 1280
                    bh_total = int(display_bounds.get("height", 720)) if display_bounds else 720
                    bx0 = int(display_bounds.get("x", 0)) if display_bounds else 0
                    by0 = int(display_bounds.get("y", 0)) if display_bounds else 0
                    aw = int(round(float(args.get("norm_w", 0.0) or 0.0) * bw_total))
                    ah = int(round(float(args.get("norm_h", 0.0) or 0.0) * bh_total))
                    ax2 = bx0 + int(round(float(args.get("to_norm_x", args.get("norm_x", 0.5)) or 0.5) * bw_total))
                    ay2 = by0 + int(round(float(args.get("to_norm_y", args.get("norm_y", 0.5)) or 0.5) * bh_total))
                    if hasattr(annotation_state, "show_annotation"):
                        annotation_state.show_annotation(
                            kind,
                            px,
                            py,
                            w=aw,
                            h=ah,
                            x2=ax2,
                            y2=ay2,
                            label=str(args.get("text") or ("" if kind in ("box", "highlight", "circle") else kind)),
                            norm_x=float(args.get("norm_x", 0.5)),
                            norm_y=float(args.get("norm_y", 0.5)),
                            semantic_color=sem_color,
                            ttl_s=8.0,
                        )
                    else:
                        annotation_state.show_text_reply(
                            px,
                            py,
                            label=str(args.get("text") or args.get("kind") or "label"),
                            norm_x=float(args.get("norm_x", 0.5)),
                            norm_y=float(args.get("norm_y", 0.5)),
                            semantic_color=sem_color,
                        )
            if inspect.iscoroutinefunction(executor):
                outcome = await executor(tool, args)
            else:
                outcome = await asyncio.to_thread(executor, tool, args)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            if slow_closer_task is not None and not slow_closer_task.done():
                slow_closer_task.cancel()
                await asyncio.gather(slow_closer_task, return_exceptions=True)
                slow_closer_task = None

            on_event(LiveDuplexEvent("action_executed", {"name": tool, "args": dict(args), "result": outcome}))
            is_err = not bool((outcome or {}).get("ok", True))

            if callable(budget_check_fn):
                post_budget = budget_check_fn("after_step")
                if isinstance(post_budget, Mapping) and post_budget.get("stopped"):
                    if not budget_stop_triggered:
                        budget_stop_triggered = True
                        await _drain_queued_actions()
                        if is_turn_scoped:
                            await _close_active_socket("budget_exceeded")
                        stop_event.set()
                        action_queue.put_nowait(None)
                        on_event(LiveDuplexEvent("budget_exceeded", dict(post_budget)))
                    return

            if stop_event.is_set():
                return

            active_sess = cur_session if is_turn_scoped else session
            same_origin_socket = (
                active_sess is not None
                and active_sess is origin_session
                and not getattr(active_sess, "_closed", False)
            )
            if same_origin_socket:
                if is_mutating and not is_err and capture is not None:
                    try:
                        post_img = await asyncio.to_thread(sample)
                        if post_img is not None:
                            if annotation_state is not None:
                                annotation_state.update_backdrop_frame(post_img, display_bounds=display_bounds)
                            new_sig = await asyncio.to_thread(_compute_frame_sig, post_img)
                            if await _send_frame_to_session(active_sess, post_img, force=True):
                                last_sent_frame_sig = new_sig
                                metrics.note_video_frame_sent()
                    except DisplayUnavailableError:
                        pass
                await _send_tool_result_on(active_sess, call_id, tool, outcome, is_error=is_err)
            elif is_turn_scoped:
                verified_silent_complete = (
                    not speak_replies
                    and not is_visual
                    and isinstance(outcome, Mapping)
                    and outcome.get("goal_verified") is True
                    and outcome.get("state_changed") is True
                )
                if not verified_silent_complete:
                    resumed = (
                        cur_session
                        if (cur_session is not None and socket_open_evt.is_set() and not getattr(cur_session, "_closed", False))
                        else (await _ensure_socket_open("tool_result_resume") if callable(session_factory) else None)
                    )
                    if resumed is not None:
                        await _await_ready_for_session(resumed, ready_ev=socket_ready_evt)
                        if capture is not None:
                            try:
                                post_img = await asyncio.to_thread(sample)
                                if post_img is not None:
                                    if annotation_state is not None:
                                        annotation_state.update_backdrop_frame(post_img, display_bounds=display_bounds)
                                    new_sig = await asyncio.to_thread(_compute_frame_sig, post_img)
                                    if await _send_frame_to_session(resumed, post_img, force=True):
                                        last_sent_frame_sig = new_sig
                                        metrics.note_video_frame_sent()
                                        primed_session_ids.add(id(resumed))
                            except DisplayUnavailableError:
                                pass
                        # Never send origin_session's function_result call_id onto a different WebSocket
                        # (Gemini rejects unknown call_ids with invalid_request and terminates the session).
                        has_real_ws = getattr(resumed, "_ws", None) is not None
                        text_sender = getattr(resumed, "send_text_input", None)
                        wire_outcome = compact_live_tool_result(outcome) if compact_tool_results else outcome
                        if has_real_ws and callable(text_sender):
                            metrics.note_tool_output_sent(wire_outcome, raw_payload=outcome)
                            await text_sender(
                                json.dumps(
                                    {
                                        "tool_result": {
                                            "call_id": call_id,
                                            "name": tool,
                                            "is_error": is_err,
                                            "result": wire_outcome,
                                        }
                                    },
                                    ensure_ascii=False,
                                )
                            )
                        elif not has_real_ws:
                            await _send_tool_result_on(resumed, call_id, tool, outcome, is_error=is_err)
        except asyncio.CancelledError:
            await _send_tool_result_for_origin(origin_session, call_id, tool, {"ok": False, "error": "interrupted"}, is_error=True)
            raise
        finally:
            if slow_closer_task is not None and not slow_closer_task.done():
                slow_closer_task.cancel()
                await asyncio.gather(slow_closer_task, return_exceptions=True)
            if lease_token is not None:
                desktop_acting_lease.release(lease_token)

    async def action_worker():
        nonlocal active_action_task, active_action_name
        while not stop_event.is_set():
            item = await action_queue.get()
            if item is None:
                action_queue.task_done()
                return
            origin_s, call_id, name, args = item
            active_action_name = name
            task = asyncio.create_task(_execute_tool_call(origin_s, call_id, name, args))
            active_action_task = task
            try:
                await task
            except asyncio.CancelledError:
                if stop_event.is_set():
                    action_queue.task_done()
                    raise
            except Exception:
                pass
            finally:
                if active_action_task is task:
                    active_action_task = None
                    active_action_name = ""
                action_queue.task_done()

    async def listen_continuous():
        async for event in cur_session.events():
            if event.kind == "usage":
                metrics.note_usage(event.data)
            elif event.kind == "audio":
                pcm_out = (event.data or {}).get("pcm") or b""
                if pcm_out:
                    metrics.note_model_audio_out(len(pcm_out))
            elif event.kind == "transcript_model":
                if str((event.data or {}).get("text") or ""):
                    metrics.note_model_event_out()
            elif event.kind == "tool_call":
                metrics.note_model_event_out()
            on_event(event)
            if event.kind == "created":
                ready.set()
            elif event.kind == "transcript_user":
                if bool((event.data or {}).get("final")):
                    _request_video_burst(cur_session)
                if _is_explicit_correction_utterance(str((event.data or {}).get("text") or "")):
                    await _cancel_active_action("user_correction")
            elif event.kind == "barge_in":
                if _should_barge_in_cancel_action(event):
                    await _cancel_active_action("live_barge_in")
            elif event.kind == "tool_call":
                call_id = str(event.data.get("call_id") or "")
                name = str(event.data.get("name") or "")
                args = event.data.get("arguments") if isinstance(event.data.get("arguments"), Mapping) else {}
                action_queue.put_nowait((cur_session, call_id, name, args))
            if event.kind in {"stop_command", "error", "reconnect", "closed"}:
                await _cancel_active_action(f"live_{event.kind}")
                stop_event.set()
                action_queue.put_nowait(None)
                return

    async def watch_interrupt():
        while not stop_event.is_set():
            await interrupt_event.wait()
            interrupt_event.clear()
            await _cancel_active_action("user_interrupt")

    async def watch_stop():
        await stop_signal.wait()
        await _cancel_active_action("user_stop")
        stop_event.set()
        action_queue.put_nowait(None)

    async def watch_budget():
        while not stop_event.is_set() and not budget_stop_triggered:
            await asyncio.sleep(0.08)
            if stop_event.is_set() or budget_stop_triggered:
                return
            rep = budget_check_fn("watchdog") if callable(budget_check_fn) else None
            if isinstance(rep, Mapping) and rep.get("stopped"):
                await _trigger_budget_stop(rep)
                return

    async def watch_ptt_wake():
        nonlocal last_user_activity_t, ptt_audio_uncommitted
        while not stop_event.is_set():
            await ptt_wake_event.wait()
            ptt_wake_event.clear()
            if stop_event.is_set():
                return
            is_ptt = bool(ptt_active_fn()) if callable(ptt_active_fn) else False
            last_user_activity_t = metrics.now()
            if is_ptt:
                await _ensure_socket_open("ptt_start")
            elif ptt_audio_uncommitted:
                ptt_audio_uncommitted = False
                s_now = cur_session
                if s_now is not None:
                    commit_fn = getattr(s_now, "commit_input_audio", None)
                    try:
                        if callable(commit_fn):
                            await commit_fn()
                        else:
                            await s_now.send_audio_pcm(ZERO_PCM_100MS)
                    except Exception:
                        pass

    async def turn_idle_watchdog():
        while not stop_event.is_set():
            raw_idle = turn_end_idle_s() if callable(turn_end_idle_s) else turn_end_idle_s
            idle_grace = max(0.05, float(raw_idle))
            empty_ptt_timeout = max(1.5, idle_grace * 4.0)
            poll_s = min(0.05, idle_grace / 2.0)
            await asyncio.sleep(poll_s)
            if not socket_open_evt.is_set() or cur_session is None:
                continue
            is_ptt = bool(ptt_active_fn()) if callable(ptt_active_fn) else False
            if is_ptt:
                continue
            busy_tools = (
                active_action_task is not None
                or not action_queue.empty()
                or confirm_in_progress > 0
            )
            if busy_tools:
                continue
            now_t = metrics.now()
            if (
                turn_complete_seen
                and (now_t - last_model_activity_t) >= idle_grace
                and (now_t - last_user_activity_t) >= idle_grace
            ):
                await _close_active_socket("turn_complete")
            elif (
                ptt_gated
                and not turn_model_responded
                and (now_t - last_user_activity_t) >= empty_ptt_timeout
            ):
                await _close_active_socket("ptt_no_speech_idle")

    async def _forward_audio_stream_continuous(stream: AsyncIterable[bytes]) -> None:
        await asyncio.wait_for(ready.wait(), timeout=15)
        was_speech = False
        async for chunk in stream:
            if stop_event.is_set():
                return
            if len(chunk) % 2:
                raise ValueError("Incomplete PCM16 sample")
            is_speech = pcm16_rms(chunk) >= speech_rms_threshold
            if is_speech and not was_speech:
                _request_video_burst(cur_session)
            was_speech = is_speech
            if is_speech:
                metrics.note_audio_in(len(chunk))
            await cur_session.send_audio_pcm(chunk)

    async def _forward_audio_stream_turn_scoped(stream: AsyncIterable[bytes], *, allow_wake: bool = True) -> None:
        nonlocal last_user_activity_t, ptt_audio_uncommitted
        preroll: deque[bytes] = deque()
        preroll_bytes = 0
        was_ptt = False
        was_voice_active = False
        async for chunk in stream:
            if stop_event.is_set():
                return
            if len(chunk) % 2:
                raise ValueError("Incomplete PCM16 sample")
            rms = pcm16_rms(chunk)
            is_speech = rms >= speech_rms_threshold
            is_ptt = bool(ptt_active_fn()) if callable(ptt_active_fn) else False
            voice_active = bool(is_speech or is_ptt)
            if voice_active and not was_voice_active:
                _request_video_burst()
            was_voice_active = voice_active

            if ptt_gated and allow_wake:
                if is_ptt:
                    was_ptt = True
                    s_now = await _ensure_socket_open("ptt_start")
                    if s_now is None:
                        continue
                    await _await_ready_for_session(s_now, ready_ev=socket_ready_evt)
                    await _prime_initial_turn_frame(s_now)
                    last_user_activity_t = metrics.now()
                    if rms > 0.0:
                        metrics.note_audio_in(len(chunk))
                    ptt_audio_uncommitted = True
                    await s_now.send_audio_pcm(chunk)
                else:
                    if was_ptt:
                        was_ptt = False
                        last_user_activity_t = metrics.now()
                        if ptt_audio_uncommitted:
                            ptt_audio_uncommitted = False
                            s_now = cur_session
                            if s_now is not None:
                                commit_fn = getattr(s_now, "commit_input_audio", None)
                                if callable(commit_fn):
                                    await commit_fn()
                                else:
                                    await s_now.send_audio_pcm(ZERO_PCM_100MS)
                continue

            if open_on_speech and allow_wake:
                if cur_session is None or not socket_open_evt.is_set():
                    # Never open a brand-new speech_onset socket while a tool call is executing
                    # on a suspended turn; buffer audio in preroll until the tool step finishes.
                    if (not is_speech and not is_ptt) or (_tools_busy() and not is_ptt):
                        preroll.append(chunk)
                        preroll_bytes += len(chunk)
                        while preroll_bytes > _PREROLL_MAX_BYTES and len(preroll) > 1:
                            preroll_bytes -= len(preroll.popleft())
                        continue
                    s_now = await _ensure_socket_open("ptt_start" if is_ptt else "speech_onset")
                    if s_now is None:
                        continue
                    await _await_ready_for_session(s_now, ready_ev=socket_ready_evt)
                    await _prime_initial_turn_frame(s_now)
                    while preroll:
                        pre_chunk = preroll.popleft()
                        await s_now.send_audio_pcm(pre_chunk)
                    preroll_bytes = 0
                    last_user_activity_t = metrics.now()
                    if is_speech or rms > 0.0:
                        metrics.note_audio_in(len(chunk))
                    if is_ptt:
                        ptt_audio_uncommitted = True
                    await s_now.send_audio_pcm(chunk)
                    continue

            s_now = cur_session
            if s_now is not None and socket_open_evt.is_set():
                await _await_ready_for_session(s_now, ready_ev=socket_ready_evt)
                await _prime_initial_turn_frame(s_now)
                if is_speech or is_ptt:
                    last_user_activity_t = metrics.now()
                    if is_speech or rms > 0.0:
                        metrics.note_audio_in(len(chunk))
                if is_ptt:
                    ptt_audio_uncommitted = True
                if cur_session is s_now:
                    await s_now.send_audio_pcm(chunk)

    async def send_frames_continuous():
        nonlocal last_sent_frame_sig, video_burst_requested
        await ready.wait()
        while not stop_event.is_set():
            try:
                image = await asyncio.to_thread(sample)
            except DisplayUnavailableError as exc:
                await _cancel_active_action("display_lost")
                on_event(
                    LiveDuplexEvent(
                        "display_lost",
                        {"display_id": pinned_display_id, "message": str(exc)},
                    )
                )
                stop_event.set()
                action_queue.put_nowait(None)
                return
            if image is not None:
                if annotation_state is not None:
                    annotation_state.update_backdrop_frame(image, display_bounds=display_bounds)
                new_sig = await asyncio.to_thread(_compute_frame_sig, image)
                burst_now = video_burst_requested
                if not burst_now and _frame_is_unchanged(last_sent_frame_sig, new_sig):
                    metrics.note_video_frame_skipped()
                elif await _send_frame_to_session(cur_session, image, force=burst_now):
                    if burst_now:
                        video_burst_requested = False
                    last_sent_frame_sig = new_sig
                    metrics.note_video_frame_sent()
            await asyncio.sleep(interval)

    async def send_frames_turn_scoped():
        nonlocal needs_initial_turn_frame, last_sent_frame_sig, video_burst_requested
        while not stop_event.is_set():
            if not socket_open_evt.is_set() or cur_session is None:
                try:
                    await asyncio.wait_for(socket_open_evt.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    if opted_display_ids and display_present is not None:
                        missing = [did for did in opted_display_ids if not display_present(did)]
                        if missing:
                            await _cancel_active_action("display_lost")
                            on_event(
                                LiveDuplexEvent(
                                    "display_lost",
                                    {
                                        "display_id": pinned_display_id or missing[0],
                                        "message": f"Opted-in display {missing[0]!r} disconnected.",
                                    },
                                )
                            )
                            stop_event.set()
                            action_queue.put_nowait(None)
                            return
                    continue
            s_now = cur_session
            if s_now is None or stop_event.is_set():
                continue
            await _await_ready_for_session(s_now, ready_ev=socket_ready_evt)
            if id(s_now) not in primed_session_ids:
                await _prime_initial_turn_frame(s_now)
                await asyncio.sleep(interval)
                continue
            try:
                image = await asyncio.to_thread(sample)
            except DisplayUnavailableError as exc:
                await _cancel_active_action("display_lost")
                on_event(
                    LiveDuplexEvent(
                        "display_lost",
                        {"display_id": pinned_display_id, "message": str(exc)},
                    )
                )
                stop_event.set()
                action_queue.put_nowait(None)
                return
            if image is not None and cur_session is s_now:
                if annotation_state is not None:
                    annotation_state.update_backdrop_frame(image, display_bounds=display_bounds)
                force_now = bool(needs_initial_turn_frame or video_burst_requested)
                needs_initial_turn_frame = False
                new_sig = await asyncio.to_thread(_compute_frame_sig, image)
                if not force_now and _frame_is_unchanged(last_sent_frame_sig, new_sig):
                    metrics.note_video_frame_skipped()
                elif await _send_frame_to_session(s_now, image, force=force_now):
                    if force_now and video_burst_requested:
                        video_burst_requested = False
                    last_sent_frame_sig = new_sig
                    metrics.note_video_frame_sent()
            await asyncio.sleep(interval)

    tasks: list[asyncio.Task[Any]] = []
    if not is_turn_scoped:
        if cur_session is None:
            if not callable(session_factory):
                raise ValueError("run_live_desktop requires session or session_factory")
            cur_session = session_factory()
        try:
            await cur_session.connect()
            metrics.note_socket_opened(reason="continuous_start")
            listen_task = asyncio.create_task(listen_continuous())
            worker_task = asyncio.create_task(action_worker())
            tasks = [listen_task, worker_task]
            if audio is not None:
                tasks.append(asyncio.create_task(_forward_audio_stream_continuous(audio)))
            if system_audio is not None:
                tasks.append(asyncio.create_task(_forward_audio_stream_continuous(system_audio)))
            if capture is not None:
                tasks.append(asyncio.create_task(send_frames_continuous()))
            if interrupt_event is not None:
                tasks.append(asyncio.create_task(watch_interrupt()))
            if stop_signal is not None:
                tasks.append(asyncio.create_task(watch_stop()))
            if callable(budget_check_fn):
                tasks.append(asyncio.create_task(watch_budget()))
            pending = set(tasks)
            while listen_task in pending and not stop_event.is_set():
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        finally:
            action_queue.put_nowait(None)
            await _cancel_active_action("session_closed")
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await cur_session.close()
            finally:
                metrics.note_socket_closed("session_closed")
        return metrics

    # Turn-scoped lifecycle: open socket on PTT/speech onset, suspend on slow tool wait, close on turn end.
    try:
        start_immediately = (not ptt_gated and not open_on_speech) or (
            callable(ptt_active_fn) and bool(ptt_active_fn())
        )
        if start_immediately:
            await _ensure_socket_open("session_start")

        stop_wait_task = asyncio.create_task(stop_event.wait())
        worker_task = asyncio.create_task(action_worker())
        watchdog_task = asyncio.create_task(turn_idle_watchdog())
        tasks = [stop_wait_task, worker_task, watchdog_task]
        if audio is not None:
            tasks.append(asyncio.create_task(_forward_audio_stream_turn_scoped(audio, allow_wake=True)))
        if system_audio is not None:
            tasks.append(asyncio.create_task(_forward_audio_stream_turn_scoped(system_audio, allow_wake=False)))
        if capture is not None:
            tasks.append(asyncio.create_task(send_frames_turn_scoped()))
        if ptt_wake_event is not None:
            tasks.append(asyncio.create_task(watch_ptt_wake()))
        if interrupt_event is not None:
            tasks.append(asyncio.create_task(watch_interrupt()))
        if stop_signal is not None:
            tasks.append(asyncio.create_task(watch_stop()))
        if callable(budget_check_fn):
            tasks.append(asyncio.create_task(watch_budget()))

        pending = set(tasks)
        while stop_wait_task in pending and not stop_event.is_set():
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc is not None:
                    raise exc
                if task is not stop_wait_task and conn_listen_task is not None and conn_listen_task.done():
                    c_exc = conn_listen_task.exception()
                    if c_exc is not None:
                        raise c_exc
    finally:
        stop_event.set()
        action_queue.put_nowait(None)
        await _cancel_active_action("session_closed")
        await _close_active_socket("session_closed")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return metrics
