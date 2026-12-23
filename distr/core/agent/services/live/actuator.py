"""Standalone, socket-free Basejump screen actuator for the DecisionsAI Orchestrator.

Exposes Basejump's perception, semantic targeting, background non-cursor-stealing
input, visual co-pilot overlay, post-action verification, safety gating, and
three-layer diagnostic recorder as a direct callable actuator — with:
- Zero Gemini / OpenRouter / OpenAI Live S2S WebSocket opened
- Zero microphone capture or ``_suspend_main_voice_for_live()`` suspension
- First-class refusal authority (goal violation, ambiguity, missing target,
  modal/window occlusion disagreement, stale-precondition rebase, user yield)
- On-demand-only masked screenshot frames (``frame_b64`` omitted unless
  ``request_frame=True``)
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from io import BytesIO
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Optional
import uuid

from PIL import Image

from distr.core.agent.services.live.background_input import MacBackgroundInput
from distr.core.agent.services.live.basejump_reflex import RefusedTurnTracker
from distr.core.agent.services.live.scene_graph import (
    ActionRewindStack,
    AXObserverInvalidator,
    LiveSceneGraph,
    RewindEntry,
    SpeculativeIntentCache,
    wait_for_ax_action_receipt,
)
from distr.core.agent.services.live.browser_tabs import (
    BROWSERS,
    TabRequest,
    canonical_browser_name,
    clean_tab_title,
    describe_tabs_for_tree,
    raise_browser_window,
    read_active_tab_state,
    read_tabs,
    resolve_with_candidates,
)
from distr.core.agent.services.live.diagnostic_log import (
    BaseJumpRunRecorder,
    RunGoal,
    build_budget_stop_report,
    default_runs_root,
    estimate_text_tokens,
    evaluate_pre_action_goal_gate,
    resolve_run_budget_limits,
)
from distr.core.agent.services.live.input_monitor import (
    ESCAPE_KEYCODE,
    LiveKeyboardMonitor,
)
from distr.core.agent.services.live.live_control import WindowControl
from distr.core.agent.services.live.screen_index import lock_resolved_target
from distr.core.agent.services.live.targeting_calibration import visual_servo_point
from distr.core.agent.services.live.target_resolver import (
    AXElement,
    EmptyVisionResponseError,
    LiveTargetResolver,
    ResolvedTarget,
    _call_configured_cheap_text_model,
    _call_configured_vision_model,
    _norm_words,
    _parse_json_object,
    collect_macos_ax_elements,
    rank_ax_elements,
)
from distr.core.agent.services.s2s.desktop import _tool_call_to_command
from distr.core.agent.services.s2s.gemini_live_duplex import encode_masked_video_frame
from distr.core.capture.live_frames import DisplayUnavailableError
from distr.core.safety.acting_lease import ActingLeaseError, desktop_acting_lease
from distr.core.safety.computer_gate import GateVerdict, SafetyGate
from distr.gui.copilot_overlay import CopilotAnnotationState, MouseYieldMonitor
from distr.gui.oracle.live_panel import LiveDisplayOption, discover_displays
from distr.gui.oracle.live_runtime import (
    PointerConfinementError,
    _default_multi_display_capture,
    _default_pinned_display_capture,
    _display_containing_point,
    compute_union_bounds,
    map_action_to_opted_in_displays,
)

logger = logging.getLogger(__name__)

def _discover_actuator_displays() -> tuple[LiveDisplayOption, ...]:
    """Discover attached displays via Qt when a QApplication exists, or via Quartz when headless."""
    qt_disps = tuple(discover_displays() or ())
    if qt_disps:
        return qt_disps
    if sys.platform != "darwin":
        return ()
    try:
        import Quartz as Q  # type: ignore

        err, ids, count = Q.CGGetActiveDisplayList(16, None, None)
        if err != 0 or not ids:
            return ()
        main_id = int(Q.CGMainDisplayID())
        out: list[LiveDisplayOption] = []
        for idx, raw_did in enumerate(list(ids)[: int(count or 0)]):
            did = int(raw_did)
            b = Q.CGDisplayBounds(did)
            w_pt = max(1, int(round(float(b.size.width))))
            h_pt = max(1, int(round(float(b.size.height))))
            x_pt = int(round(float(b.origin.x)))
            y_pt = int(round(float(b.origin.y)))
            scale = 1.0
            try:
                mode = Q.CGDisplayCopyDisplayMode(did)
                if mode is not None:
                    px_w = float(Q.CGDisplayModeGetPixelWidth(mode) or w_pt)
                    if w_pt > 0 and px_w >= w_pt:
                        scale = round(px_w / float(w_pt), 2) or 1.0
            except Exception:
                pass
            out.append(
                LiveDisplayOption(
                    display_id=str(did),
                    name=f"Display {idx + 1} [id {did}]",
                    width=w_pt,
                    height=h_pt,
                    x=x_pt,
                    y=y_pt,
                    is_primary=(did == main_id),
                    scale_factor=scale,
                )
            )
        return tuple(out)
    except Exception:
        return ()
VALID_ACTUATOR_STATUSES = frozenset({
    "acted_verified",
    "acted_unverified",
    "unverified",
    "vision_unavailable",
    "refused_ambiguous",
    "refused_missing",
    "refused_disagreement",
    "refused_goal_violation",
    "refused_vision_empty",
    "refused_budget_exceeded",
    "interrupted_by_user",
})

_MUTATING_VERBS = frozenset({
    "click",
    "double",
    "double_click",
    "right",
    "right_click",
    "type",
    "type_text",
    "fill",
    "key",
    "press",
    "press_keys",
    "scroll",
    "drag",
    "drag_to",
    "navigate",
    "activate_browser_tab",
    "select_browser_tab",
    "launch_app",
    "focus_window",
})

_POINTER_TARGET_REQUIRED_VERBS = frozenset({
    "click",
    "double",
    "double_click",
    "right",
    "right_click",
    "move",
    "hover",
    "fill",
})

_MODAL_ROLES = frozenset({"AXSheet", "AXDialog"})
_MODAL_SUBROLES = frozenset({"AXSheet", "AXDialog", "AXSystemDialog", "AXModalDialog", "AXAlert"})


def _normalize_ref_id(ref_val: Any) -> str:
    raw = str(ref_val or "").strip()
    if not raw:
        return ""
    if raw.startswith("@"):
        return raw
    return f"@{raw}"


def _format_bounds(x: int, y: int, width: int, height: int) -> dict[str, int]:
    w = max(0, int(width))
    h = max(0, int(height))
    left = int(x - w // 2) if w > 0 else int(x)
    top = int(y - h // 2) if h > 0 else int(y)
    return {
        "x": left,
        "y": top,
        "center_x": int(x),
        "center_y": int(y),
        "width": w,
        "height": h,
    }


def _coerce_strict_goal(goal_input: Any, *, allow_desktop_control: bool = True) -> RunGoal:
    """Build an immutable RunGoal without inventing prohibitions the operator did not state."""
    if isinstance(goal_input, RunGoal):
        return goal_input

    if isinstance(goal_input, Mapping):
        verb = str(goal_input.get("verb") or ("collaborate" if allow_desktop_control else "read_only")).strip().lower()
        target = str(goal_input.get("target") or "shared_displays").strip()
        succ = str(
            goal_input.get("success_condition")
            or (f"{verb} {target} verified on screen" if target != "shared_displays" else "Requested outcome verified on shared displays")
        ).strip()
        raw_prohibited = goal_input.get("prohibited_actions")
        explicit_p: list[str] = []
        if isinstance(raw_prohibited, Sequence) and not isinstance(raw_prohibited, (str, bytes)):
            for item in raw_prohibited:
                s = str(item or "").strip().lower()
                if s and s not in explicit_p:
                    explicit_p.append(s)
        if not allow_desktop_control:
            for act in ("click", "type", "key", "scroll", "navigate", "drag"):
                if act not in explicit_p:
                    explicit_p.append(act)
        raw_req = str(goal_input.get("raw_request") or f"{verb} {target}").strip()
        return RunGoal(
            verb=verb,
            target=target,
            success_condition=succ,
            prohibited_actions=tuple(explicit_p),
            raw_request=raw_req,
        )

    return RunGoal.from_input(goal_input, allow_desktop_control=allow_desktop_control)


def default_macos_foreground_inspector(displays: Sequence[Any] = ()) -> dict[str, Any]:
    """Inspect live macOS frontmost app, focused window title, and any modal/sheet blocker."""
    out: dict[str, Any] = {
        "frontmost_owner": "",
        "window_title": "",
        "pid": 0,
        "window_id": 0,
        "modal_surface": "",
        "modal_owner": "",
    }
    if sys.platform != "darwin":
        return out
    try:
        import AppKit  # type: ignore
        import ApplicationServices as AS  # type: ignore
        import Quartz as Q  # type: ignore
    except Exception:
        return out

    own_pid = os.getpid()
    front_pid = 0
    front_name = ""
    try:
        front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is not None:
            fpid = int(front.processIdentifier())
            if fpid and fpid != own_pid:
                front_pid = fpid
                front_name = str(front.localizedName() or "").strip()
    except Exception:
        pass

    # Inspect Quartz top visible windows (layer 0 + modal/alert layers)
    try:
        wins = Q.CGWindowListCopyWindowInfo(
            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
            Q.kCGNullWindowID,
        ) or []
        for w in wins:
            pid = int(w.get("kCGWindowOwnerPID") or 0)
            if not pid or pid == own_pid:
                continue
            layer = int(w.get("kCGWindowLayer", 0) or 0)
            owner = str(w.get("kCGWindowOwnerName") or "").strip()
            wname = str(w.get("kCGWindowName") or "").strip()
            b = w.get("kCGWindowBounds") or {}
            bw, bh = float(b.get("Width", 0)), float(b.get("Height", 0))
            if bw < 40 or bh < 30:
                continue
            if displays:
                cx = int(float(b.get("X", 0)) + bw / 2.0)
                cy = int(float(b.get("Y", 0)) + bh / 2.0)
                if _display_containing_point(displays, cx, cy) is None:
                    continue
            if layer > 0 and owner in ("SecurityAgent", "UserNotificationCenter", "CoreServicesUIAgent", "System Events"):
                out["modal_surface"] = f"{owner}: {wname or 'System dialog'}"
                out["modal_owner"] = owner
            if out["pid"] == 0 and layer == 0:
                out["pid"] = pid
                out["window_id"] = int(w.get("kCGWindowNumber") or 0)
                out["frontmost_owner"] = owner or front_name
                out["window_title"] = wname
    except Exception:
        pass

    if front_name and not out["frontmost_owner"]:
        out["frontmost_owner"] = front_name
        out["pid"] = front_pid

    # Check AXFocusedWindow title + modal AXSheet / AXDialog children on the frontmost PID
    target_pid = out["pid"] or front_pid
    if target_pid:
        try:
            def _attr(node: Any, name: str) -> Any:
                err, val = AS.AXUIElementCopyAttributeValue(node, name, None)
                return val if err == 0 else None

            app_el = AS.AXUIElementCreateApplication(int(target_pid))
            fwin = _attr(app_el, "AXFocusedWindow")
            if fwin is None:
                awins = _attr(app_el, "AXWindows") or []
                fwin = awins[0] if awins else None
            if fwin is not None:
                ax_title = str(_attr(fwin, "AXTitle") or "").strip()
                if ax_title and not out["window_title"]:
                    out["window_title"] = ax_title
                subrole = str(_attr(fwin, "AXSubrole") or "").strip()
                role = str(_attr(fwin, "AXRole") or "").strip()
                if role in _MODAL_ROLES or subrole in _MODAL_SUBROLES:
                    out["modal_surface"] = f"{out['frontmost_owner']} {subrole or role}: {ax_title or 'Modal dialog'}"
                    out["modal_owner"] = out["frontmost_owner"]
                else:
                    for ch in list(_attr(fwin, "AXChildren") or ())[:40]:
                        c_role = str(_attr(ch, "AXRole") or "").strip()
                        c_sub = str(_attr(ch, "AXSubrole") or "").strip()
                        if c_role in _MODAL_ROLES or c_sub in _MODAL_SUBROLES:
                            c_title = str(_attr(ch, "AXTitle") or _attr(ch, "AXDescription") or "Sheet").strip()
                            out["modal_surface"] = f"{out['frontmost_owner']} {c_role or c_sub}: {c_title}"
                            out["modal_owner"] = out["frontmost_owner"]
                            break
        except Exception:
            pass

    return out


def default_macos_scroll_inspector(pid: int) -> dict[str, bool]:
    """Inspect whether the focused window of ``pid`` exposes a scrollable AXScrollArea / AXWebArea."""
    default = {"scrollable": False, "can_scroll_down": False, "can_scroll_up": False}
    if sys.platform != "darwin" or not pid:
        return default
    try:
        import ApplicationServices as AS  # type: ignore

        def _attr(node: Any, name: str) -> Any:
            err, val = AS.AXUIElementCopyAttributeValue(node, name, None)
            return val if err == 0 else None

        app_el = AS.AXUIElementCreateApplication(int(pid))
        wins = _attr(app_el, "AXWindows") or []
        if not wins:
            return default
        stack = [wins[0]]
        visited = 0
        while stack and visited < 160:
            node = stack.pop()
            visited += 1
            role = str(_attr(node, "AXRole") or "")
            if role in ("AXScrollArea", "AXWebArea"):
                vbar = _attr(node, "AXVerticalScrollBar")
                if vbar is not None:
                    val = _attr(vbar, "AXValue")
                    try:
                        fval = float(val)
                        return {
                            "scrollable": True,
                            "can_scroll_down": fval < 0.99,
                            "can_scroll_up": fval > 0.01,
                        }
                    except (TypeError, ValueError):
                        return {"scrollable": True, "can_scroll_down": True, "can_scroll_up": True}
                if role == "AXWebArea":
                    return {"scrollable": True, "can_scroll_down": True, "can_scroll_up": True}
            for ch in list(_attr(node, "AXChildren") or ())[:40]:
                stack.append(ch)
    except Exception:
        pass
    return default


def find_near_misses(
    elements: Sequence[AXElement],
    query: str,
    resolver: LiveTargetResolver,
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return top partial/prefix AX near-misses (registered as @tN refs) when strict matching misses."""
    q_words = [w for w in _norm_words(query) if len(w) >= 2]
    if not q_words:
        return []
    q_joined = "".join(q_words)
    scored: list[tuple[float, AXElement]] = []
    for el in elements:
        if not el.label.strip():
            continue
        ew = _norm_words(el.label)
        ej = "".join(ew)
        if not ew:
            continue
        overlap = 0.0
        for qw in q_words:
            if any(qw == x for x in ew):
                overlap += 1.0
            elif any(x.startswith(qw[:3]) or qw.startswith(x[:3]) for x in ew if len(x) >= 3 and len(qw) >= 3):
                overlap += 0.6
            elif len(qw) >= 3 and (qw in ej or (len(ej) >= 4 and ej in q_joined)):
                overlap += 0.55
        if overlap <= 0.0:
            continue
        sc = round(overlap / float(len(q_words)), 3)
        if el.is_frontmost:
            sc = round(sc + 0.15, 3)
        scored.append((sc, el))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    results: list[dict[str, Any]] = []
    seen_labels: set[tuple[str, str, int, int]] = set()
    for sc, el in scored:
        sig = (el.role, el.label.strip().lower(), int(el.x) // 16, int(el.y) // 16)
        if sig in seen_labels:
            continue
        seen_labels.add(sig)
        tpath = el.tree_path or f"{el.owner or 'App'} > {el.role}[{el.label!r}]"
        rt = ResolvedTarget(
            x=int(el.x),
            y=int(el.y),
            label=el.label,
            via="ax",
            role=el.role,
            display_id=str(el.display_id),
            score=sc,
            width=int(el.width),
            height=int(el.height),
            tree_path=tpath,
            match_status="unique",
            candidate_count=1,
            origin_via="ax",
        )
        ref = resolver.register_ref(rt)
        results.append({
            "ref_id": f"@{ref}",
            "label": el.label,
            "role": el.role,
            "tree_path": tpath,
            "bounds": _format_bounds(el.x, el.y, el.width, el.height),
            "display_id": str(el.display_id),
            "score": sc,
        })
        if len(results) >= limit:
            break
    return results


class _ActuatorAbortedError(Exception):
    """Raised internally when physical double-Escape or user takeover aborts an in-flight step."""

    def __init__(
        self,
        *,
        reason: str = "double_escape",
        phase: str = "executing",
        progress: str = "",
        os_dispatched: bool = False,
    ) -> None:
        super().__init__(f"Actuator step aborted ({reason}) during {phase}")
        self.reason = reason
        self.phase = phase
        self.progress = progress
        self.os_dispatched = bool(os_dispatched)


@dataclass
class _InFlightStepState:
    """Thread-safe cancellation state for a single in-flight BaseJumpActuator.act() call."""

    run_id: str
    action_desc: str
    loop: asyncio.AbstractEventLoop
    abort_async_event: asyncio.Event
    abort_thread_event: threading.Event
    started_mono: float = field(default_factory=time.monotonic)
    phase: str = "initializing"
    progress: str = ""
    os_dispatched: bool = False
    reason: str = ""
    aborted: bool = False

    def trigger(self, reason: str = "double_escape") -> None:
        if not self.reason:
            self.reason = str(reason or "double_escape")
        self.aborted = True
        self.abort_thread_event.set()
        try:
            self.loop.call_soon_threadsafe(self.abort_async_event.set)
        except RuntimeError:
            pass


@dataclass
class _ActuatorRunContext:
    run_id: str
    goal: RunGoal
    recorder: BaseJumpRunRecorder
    resolver: LiveTargetResolver
    control: Optional[WindowControl]
    created_mono: float = field(default_factory=time.monotonic)
    last_step_mono: float = 0.0
    step_count: int = 0
    last_foreground_owner: str = ""
    last_foreground_title: str = ""
    human_intervened: bool = False
    interrupted_flag: bool = False
    last_click: Optional[tuple[Any, tuple[int, int], Any]] = None
    refusal_counts: dict[tuple[str, str], int] = field(default_factory=dict)
    spent_usd: float = 0.0
    budget_stop: Optional[dict[str, Any]] = None
    scene_revision: int = 0
    last_post_sha256: str = ""
    refused_tracker: RefusedTurnTracker = field(default_factory=lambda: RefusedTurnTracker(max_consecutive_refused=3))
    rewind_stack: ActionRewindStack = field(default_factory=ActionRewindStack)


class BaseJumpActuator:
    """Socket-free, refusal-capable desktop actuator built on Basejump's core machinery."""

    def __init__(
        self,
        *,
        displays: Optional[Sequence[LiveDisplayOption]] = None,
        display_present: Optional[Callable[[str], bool]] = None,
        background_input: Any = None,
        background_only_pointer: bool = True,
        tool_executor: Optional[Callable[[str, Mapping[str, Any]], Any]] = None,
        ax_collector: Optional[Callable[[Sequence[Any]], Sequence[AXElement]]] = None,
        vision_caller: Optional[Callable[[Any, str], Any]] = None,
        verifier_caller: Optional[Callable[..., Any]] = None,
        frame_capturer: Optional[Callable[[], Any]] = None,
        foreground_inspector: Optional[Callable[[], Mapping[str, Any]]] = None,
        scroll_inspector: Optional[Callable[[int], Mapping[str, bool]]] = None,
        safety_gate: Optional[SafetyGate] = None,
        confirm_action: Optional[Callable[[str, Mapping[str, Any], GateVerdict], Any]] = None,
        annotation_state: Optional[CopilotAnnotationState] = None,
        on_ensure_overlay: Optional[Callable[[Mapping[str, int], Sequence[Any]], None]] = None,
        mouse_yield_monitor: Optional[MouseYieldMonitor] = None,
        pointer_pos_fn: Optional[Callable[[], Optional[tuple[int, int]]]] = None,
        keyboard_monitor: Optional[LiveKeyboardMonitor] = None,
        keyboard_monitor_factory: Optional[Callable[..., LiveKeyboardMonitor]] = None,
        auto_start_keyboard_monitor: Optional[bool] = None,
        diagnostic_root_dir: Optional[Path | str] = None,
        stale_idle_threshold_s: float = 10.0,
        max_run_cost_usd: Optional[float] = None,
        max_run_steps: Optional[int] = None,
        hit_test_fn: Optional[Callable[[int, int], Any]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.displays: tuple[LiveDisplayOption, ...] = (
            tuple(displays) if displays is not None else _discover_actuator_displays()
        )
        self._display_present = display_present
        self._background_only_pointer = bool(background_only_pointer)
        self._tool_executor = tool_executor
        self._background_input = background_input
        self._background_input_default = (background_input is None and tool_executor is None)
        self._hit_test_fn = hit_test_fn
        self._ax_collector = ax_collector
        self._vision_caller = vision_caller
        self._verifier_caller = verifier_caller
        self._injected_frame_capturer = frame_capturer
        self._foreground_inspector = foreground_inspector
        self._scroll_inspector = scroll_inspector
        self._safety_gate = (
            safety_gate
            if safety_gate is not None
            else SafetyGate(mode="drive", platform="macos", confirmations=True, fast_path=True)
        )
        self._confirm_action = confirm_action
        self.annotation_state = annotation_state if annotation_state is not None else CopilotAnnotationState()
        self._on_ensure_overlay = on_ensure_overlay
        self._pointer_pos_fn = pointer_pos_fn
        self.mouse_yield = (
            mouse_yield_monitor
            if mouse_yield_monitor is not None
            else MouseYieldMonitor(on_yield=self._on_mouse_yield)
        )
        self._inflight: Optional[_InFlightStepState] = None
        self._agent_kb_busy_until: float = 0.0
        self._kb_monitor: Optional[LiveKeyboardMonitor] = keyboard_monitor
        self._kb_monitor_factory = keyboard_monitor_factory
        if auto_start_keyboard_monitor is None:
            self._auto_start_kb_monitor = bool(
                background_input is None and tool_executor is None and ax_collector is None
            )
        else:
            self._auto_start_kb_monitor = bool(auto_start_keyboard_monitor)
        self._kb_monitor_started: bool = False
        self._diagnostic_root_dir = default_runs_root(diagnostic_root_dir)
        self._stale_idle_threshold_s = float(stale_idle_threshold_s)
        self._max_run_cost_usd, self._max_run_steps = resolve_run_budget_limits(max_run_cost_usd, max_run_steps)
        self._runs: dict[str, _ActuatorRunContext] = {}
        self._active_run_id: Optional[str] = None
        self._cached_default_capturer: Optional[Callable[[], Any]] = None
        self._warmed: bool = False
        self.warm_report: Optional[dict[str, Any]] = None
        # Hard invariant telemetry: confirms zero live S2S sockets or mic suspensions ever occur
        self.live_sockets_opened: int = 0
        self.mic_suspensions_triggered: int = 0
        # Sub-50ms Live Scene Graph + AXObserver push invalidation + Speculative Target Cache
        self._scene_graph = LiveSceneGraph(max_age_s=2.5)
        self._ax_observer = AXObserverInvalidator(self._scene_graph)
        self._speculative_cache = SpeculativeIntentCache(ttl_s=1.5)
        if self._kb_monitor is not None and self._auto_start_kb_monitor:
            self._ensure_keyboard_monitor()

    def pre_resolve_partial(
        self,
        partial_query: str,
        *,
        owner: str = "",
        window_title: str = "",
    ) -> Optional[ResolvedTarget]:
        """Speculatively pre-resolve a partial spoken query against the live in-memory AX scene graph (<1 ms)."""
        eff_owner = owner or str(self._inspect_foreground().get("frontmost_owner") or "")
        return self._speculative_cache.pre_resolve(
            partial_query,
            scene_graph=self._scene_graph,
            owner=eff_owner,
            window_title=window_title,
        )

    def last_rewind_hint(self, run_id: str = "") -> Optional[dict[str, Any]]:
        """Return the deterministic inverse step for the most recent verified mutating action."""
        with self._lock:
            rid = (run_id or self._active_run_id or "").strip()
            ctx = self._runs.get(rid)
        if ctx is None:
            return None
        top = ctx.rewind_stack.peek()
        return top.to_dict() if top is not None else None

    @property
    def is_warm(self) -> bool:
        with self._lock:
            return bool(self._warmed)

    def warm(self) -> dict[str, Any]:
        """Pre-warm input bindings, display grabbers, AX tree bridge, and vision config so Step 1 is warm."""
        t_w0 = time.monotonic()
        subsystems: dict[str, bool] = {}
        try:
            bg = self._get_background_input()
            if bg is not None:
                avail = bool(bg.available())
                if hasattr(bg, "_load_window_location_setter"):
                    bg._load_window_location_setter()
                subsystems["background_input"] = avail
            else:
                subsystems["background_input"] = (self._tool_executor is not None)
        except Exception:
            subsystems["background_input"] = False

        try:
            WindowControl._get_ax_window_fn()
            subsystems["window_control_bridge"] = True
        except Exception:
            subsystems["window_control_bridge"] = False

        try:
            cap = self._build_frame_capturer()
            subsystems["frame_capturer"] = cap is not None
        except Exception:
            subsystems["frame_capturer"] = False

        try:
            if self._ax_collector is not None:
                _ = self._ax_collector(self.displays)
                subsystems["ax_tree"] = True
            elif sys.platform == "darwin" and self.displays:
                _ = collect_macos_ax_elements(
                    self.displays,
                    max_windows=2,
                    max_nodes_per_window=80,
                    frontmost_max_nodes=160,
                )
                subsystems["ax_tree"] = True
            else:
                subsystems["ax_tree"] = False
        except Exception:
            subsystems["ax_tree"] = False

        try:
            if self._vision_caller is not None:
                subsystems["vision_config"] = True
            else:
                from distr.core.agent.services.llm.image_utils import resolve_vision_model
                from distr.core.settings import load_settings_from_db

                cfg = load_settings_from_db() or {}
                subsystems["vision_config"] = resolve_vision_model(cfg) is not None
        except Exception:
            subsystems["vision_config"] = False

        report = {
            "warmed": True,
            "warm_duration_ms": round((time.monotonic() - t_w0) * 1000.0, 2),
            "subsystems": subsystems,
        }
        with self._lock:
            self._warmed = True
            self.warm_report = report
        return report

    async def warm_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.warm)

    def is_acting(self) -> bool:
        with self._lock:
            return bool(self._inflight is not None and not self._inflight.aborted)

    def _is_agent_keyboard_busy(self) -> bool:
        return time.monotonic() < self._agent_kb_busy_until

    def _mark_agent_keyboard_busy(self, duration_s: float = 0.35) -> None:
        self._agent_kb_busy_until = max(self._agent_kb_busy_until, time.monotonic() + max(0.05, float(duration_s)))

    def _ensure_keyboard_monitor(self) -> Optional[LiveKeyboardMonitor]:
        with self._lock:
            if self._kb_monitor is None:
                factory = self._kb_monitor_factory or LiveKeyboardMonitor
                self._kb_monitor = factory(
                    on_double_escape=lambda: self.interrupt(reason="double_escape"),
                    on_user_key=self._on_physical_user_key,
                    agent_keyboard_busy=self._is_agent_keyboard_busy,
                    agent_acting=self.is_acting,
                    suppress_double_escape_when_acting=True,
                )
            mon = self._kb_monitor
            should_start = self._auto_start_kb_monitor and not self._kb_monitor_started
            if should_start:
                self._kb_monitor_started = True
        if should_start and mon is not None:
            try:
                mon.start()
            except Exception:
                pass
        return mon

    @property
    def keyboard_monitor(self) -> Optional[LiveKeyboardMonitor]:
        return self._ensure_keyboard_monitor()

    def _on_physical_user_key(self, reason: str) -> None:
        """Non-Escape physical key pressed while acting yields the in-flight action."""
        self.interrupt(reason=reason or "physical_keyboard_override")

    def interrupt(self, *, reason: str = "double_escape") -> bool:
        """Immediately preempt any in-flight actuator step without requiring a live session."""
        with self._lock:
            inflight = self._inflight
            if self._active_run_id and self._active_run_id in self._runs:
                self._runs[self._active_run_id].interrupted_flag = True
        if inflight is not None:
            inflight.trigger(reason=reason)
        desktop_acting_lease.force_release(reason=reason)
        return inflight is not None

    def handle_physical_key_event(
        self,
        keycode: int,
        *,
        is_key_up: bool = False,
        user_data: int = 0,
        modifiers: int = 0,
        t: Optional[float] = None,
    ) -> tuple[str, bool]:
        """Process a physical key event through the standalone keyboard monitor.

        Returns ``(outcome, deliver_to_foreground_app)``.
        """
        mon = self._ensure_keyboard_monitor()
        assert mon is not None
        return mon.filter_key_event(
            keycode,
            is_key_up=is_key_up,
            user_data=user_data,
            modifiers=modifiers,
            t=t,
        )

    def trigger_double_escape(self, *, t: Optional[float] = None) -> tuple[str, bool]:
        """Feed two physical Escape key-downs within the double-Escape window."""
        now = time.monotonic() if t is None else float(t)
        self.handle_physical_key_event(ESCAPE_KEYCODE, is_key_up=False, t=now)
        self.handle_physical_key_event(ESCAPE_KEYCODE, is_key_up=True, t=now + 0.02)
        outcome, deliver = self.handle_physical_key_event(ESCAPE_KEYCODE, is_key_up=False, t=now + 0.12)
        self.handle_physical_key_event(ESCAPE_KEYCODE, is_key_up=True, t=now + 0.14)
        return outcome, deliver

    def close(self) -> None:
        """Stop the standalone keyboard monitor cleanly."""
        with self._lock:
            mon = self._kb_monitor
            self._kb_monitor_started = False
        if mon is not None:
            try:
                mon.stop()
            except Exception:
                pass

    def _on_mouse_yield(self, reason: str) -> None:
        desktop_acting_lease.force_release(reason=reason)
        with self._lock:
            inflight = self._inflight
            if inflight is not None:
                if self._active_run_id and self._active_run_id in self._runs:
                    self._runs[self._active_run_id].interrupted_flag = True
            else:
                for ctx in self._runs.values():
                    ctx.human_intervened = True
        if inflight is not None:
            inflight.trigger(reason=reason or "physical_mouse_override")

    def note_human_intervention(self, run_id: Optional[str] = None, *, interrupt_in_flight: bool = False) -> None:
        """Mark that the human operator moved the physical mouse or intervened between/during calls."""
        inflight: Optional[_InFlightStepState] = None
        with self._lock:
            if interrupt_in_flight:
                inflight = self._inflight
            targets = [self._runs[run_id]] if (run_id and run_id in self._runs) else list(self._runs.values())
            for ctx in targets:
                if not interrupt_in_flight:
                    ctx.human_intervened = True
                if interrupt_in_flight:
                    ctx.interrupted_flag = True
        if inflight is not None:
            inflight.trigger(reason="user_physical_yield")
        if interrupt_in_flight:
            desktop_acting_lease.force_release(reason="user_physical_yield")

    def _get_background_input(self) -> Any:
        if self._background_input is None and self._background_input_default:
            try:
                self._background_input = MacBackgroundInput()
            except Exception:
                self._background_input_default = False
        return self._background_input

    def _read_pointer_pos(self) -> Optional[tuple[int, int]]:
        if self._pointer_pos_fn is not None:
            try:
                return self._pointer_pos_fn()
            except Exception:
                return None
        return None

    def _build_frame_capturer(self) -> Optional[Callable[[], Any]]:
        if self._injected_frame_capturer is not None:
            return self._injected_frame_capturer
        if not self.displays:
            return None
        with self._lock:
            if self._cached_default_capturer is not None:
                return self._cached_default_capturer
            try:
                from distr.core.integrations.telegram.webrtc_screen import (
                    ScreenGrabber,
                    composite_display_frames,
                    union_geometry,
                )

                if len(self.displays) == 1:
                    d0 = self.displays[0]
                    geo0: dict[str, Any] = {
                        "x": int(d0.x),
                        "y": int(d0.y),
                        "width": int(d0.width),
                        "height": int(d0.height),
                    }
                    try:
                        geo0["display_id"] = int(d0.display_id)
                    except (TypeError, ValueError):
                        pass
                    grabber0 = ScreenGrabber(geo0)

                    def _fast_single() -> Mapping[str, Any]:
                        frame, fmt = grabber0._grab_one(geo0)
                        if frame is None:
                            raise DisplayUnavailableError(
                                f'Pinned display "{d0.name}" [id {d0.display_id}] disconnected.'
                            )
                        rgb = frame[:, :, [2, 1, 0]] if fmt == "bgra" else frame
                        return {
                            "pil_image": Image.fromarray(rgb),
                            "display_id": d0.display_id,
                            "secure_rects": [],
                        }

                    self._cached_default_capturer = _fast_single
                else:
                    geos: list[dict[str, Any]] = []
                    grabbers: list[tuple[LiveDisplayOption, dict[str, Any], Any]] = []
                    for disp in self.displays:
                        geo = {
                            "x": int(disp.x),
                            "y": int(disp.y),
                            "width": int(disp.width),
                            "height": int(disp.height),
                        }
                        try:
                            geo["display_id"] = int(disp.display_id)
                        except (TypeError, ValueError):
                            pass
                        geos.append(geo)
                        grabbers.append((disp, geo, ScreenGrabber(geo)))
                    union = union_geometry(geos)
                    scale = min(1.0, 1920.0 / max(1, union["width"]))

                    def _fast_multi() -> Mapping[str, Any]:
                        parts = []
                        for disp, geo, grabber in grabbers:
                            frame, fmt = grabber._grab_one(geo)
                            if frame is None:
                                raise DisplayUnavailableError(
                                    f'Opted-in display "{disp.name}" [id {disp.display_id}] disconnected.'
                                )
                            parts.append((geo, frame, fmt))
                        canvas, fmt = composite_display_frames(union, parts, scale=scale)
                        rgb = canvas[:, :, [2, 1, 0]] if fmt == "bgra" else canvas
                        return {
                            "pil_image": Image.fromarray(rgb),
                            "display_ids": [d.display_id for d in self.displays],
                            "secure_rects": [],
                        }

                    self._cached_default_capturer = _fast_multi
            except Exception:
                self._cached_default_capturer = (
                    _default_pinned_display_capture(self.displays[0])
                    if len(self.displays) == 1
                    else _default_multi_display_capture(self.displays)
                )
            return self._cached_default_capturer

    @staticmethod
    def _decode_pil(raw_payload: Any) -> tuple[Optional[Image.Image], list[Any]]:
        if raw_payload is None:
            return None, []
        if isinstance(raw_payload, Image.Image):
            return raw_payload.convert("RGB"), []
        if isinstance(raw_payload, (bytes, bytearray)):
            try:
                with Image.open(BytesIO(bytes(raw_payload))) as im:
                    return im.convert("RGB"), []
            except Exception:
                return None, []
        if isinstance(raw_payload, Mapping):
            rects = list(raw_payload.get("secure_rects") or ())
            img_obj = raw_payload.get("pil_image")
            if isinstance(img_obj, Image.Image):
                return img_obj.convert("RGB"), rects
            raw_bytes = raw_payload.get("png_bytes") or raw_payload.get("jpeg_bytes") or raw_payload.get("bytes")
            if isinstance(raw_bytes, (bytes, bytearray)):
                try:
                    with Image.open(BytesIO(bytes(raw_bytes))) as im:
                        return im.convert("RGB"), rects
                except Exception:
                    return None, rects
            b64 = raw_payload.get("data") or raw_payload.get("image") or raw_payload.get("image_base64")
            if isinstance(b64, Image.Image):
                return b64.convert("RGB"), rects
            if isinstance(b64, str) and b64:
                try:
                    with Image.open(BytesIO(base64.b64decode(b64))) as im:
                        return im.convert("RGB"), rects
                except Exception:
                    return None, rects
        return None, []

    def _inspect_foreground(self) -> dict[str, Any]:
        if self._foreground_inspector is not None:
            raw = dict(self._foreground_inspector() or {})
            return {
                "frontmost_owner": str(raw.get("frontmost_owner") or raw.get("owner") or ""),
                "window_title": str(raw.get("window_title") or raw.get("title") or ""),
                "pid": int(raw.get("pid") or 0),
                "window_id": int(raw.get("window_id") or 0),
                "modal_surface": str(raw.get("modal_surface") or ""),
                "modal_owner": str(raw.get("modal_owner") or ""),
            }
        return default_macos_foreground_inspector(self.displays)

    def _inspect_scroll(self, pid: int) -> dict[str, bool]:
        if self._scroll_inspector is not None:
            raw = dict(self._scroll_inspector(pid) or {})
            scrollable = bool(raw.get("scrollable", raw.get("can_scroll", False)))
            return {
                "scrollable": scrollable,
                "can_scroll_down": bool(raw.get("can_scroll_down", scrollable and not raw.get("at_bottom", False))),
                "can_scroll_up": bool(raw.get("can_scroll_up", scrollable and not raw.get("at_top", True))),
            }
        return default_macos_scroll_inspector(pid)

    def get_recorder(self, run_id: str) -> Optional[BaseJumpRunRecorder]:
        with self._lock:
            ctx = self._runs.get(run_id)
            return ctx.recorder if ctx is not None else None

    def finish_run(self, run_id: str, reason: str = "completed") -> Optional[Path]:
        with self._lock:
            ctx = self._runs.get(run_id)
        if ctx is None:
            return None
        return ctx.recorder.finish_run(reason=reason)

    def export_run(
        self,
        run_id: str,
        output_path: Optional[Path | str] = None,
        *,
        format: str = "json",
        embed_frames: bool = True,
    ) -> Optional[Path]:
        with self._lock:
            ctx = self._runs.get(run_id)
        if ctx is None:
            return None
        return ctx.recorder.export(output_path=output_path, format=format, embed_frames=embed_frames)

    def _get_or_create_run(
        self,
        run_id: str,
        goal: Any,
        *,
        vision_token_box: list[int],
    ) -> _ActuatorRunContext:
        rid = (run_id or "").strip() or (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
        with self._lock:
            existing = self._runs.get(rid)
            if existing is not None:
                return existing

            locked_goal = _coerce_strict_goal(goal, allow_desktop_control=True)
            cap_fn = self._build_frame_capturer()
            union_bounds = compute_union_bounds(self.displays)

            def _latest_pil() -> Optional[Image.Image]:
                if cap_fn is None:
                    return getattr(self.annotation_state, "_backdrop_image", None)
                img, _ = self._decode_pil(cap_fn())
                if img is not None and union_bounds:
                    self.annotation_state.update_backdrop_frame(img, display_bounds=union_bounds)
                return img

            async def _tracked_vision(img: Any, prompt: str) -> str:
                caller = self._vision_caller or _call_configured_vision_model
                res = caller(img, prompt)
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], Mapping):
                    reply_str = str(res[0] or "")
                    u = res[1]
                    vision_token_box[0] += int(u.get("tokens_in") or (1290 + estimate_text_tokens(prompt)))
                    vision_token_box[1] += int(u.get("tokens_out") or estimate_text_tokens(reply_str))
                    return reply_str
                reply_str = res[0] if isinstance(res, tuple) else str(res or "")
                if reply_str.strip():
                    vision_token_box[0] += 1290 + estimate_text_tokens(prompt)
                    vision_token_box[1] += estimate_text_tokens(str(reply_str))
                return str(reply_str)

            resolver = LiveTargetResolver(
                self.displays,
                display_bounds=union_bounds,
                get_latest_frame=_latest_pil,
                ax_collector=self._ax_collector,
                vision_caller=_tracked_vision,
                ambiguity_policy="ask",
            )
            bg = self._get_background_input()
            control = WindowControl(bg, self.displays) if (bg is not None and self._tool_executor is None) else None
            recorder = BaseJumpRunRecorder(
                goal=locked_goal,
                goal_locked=True,
                allow_desktop_control=True,
                provider="orchestrator_actuator",
                model="base_jump_act",
                root_dir=self._diagnostic_root_dir,
                run_id=rid,
                frame_capturer=cap_fn,
                preserve_exact_goal=True,
            )
            try:
                from distr.core.agent.services.live.doctor import run_basejump_doctor

                km = getattr(self, "_keyboard_monitor", None)
                active_taps = 1 if (km is not None and getattr(km, "running", False)) else 0
                recorder.record_doctor_report(
                    run_basejump_doctor(active_event_taps=active_taps, active_screen_watchers=1)
                )
            except Exception:
                pass
            ctx = _ActuatorRunContext(
                run_id=rid,
                goal=locked_goal,
                recorder=recorder,
                resolver=resolver,
                control=control,
            )
            self._runs[rid] = ctx
            return ctx

    @staticmethod
    def _box_averaged_crop_changed(
        before_img: Optional[Image.Image],
        after_img: Optional[Image.Image],
        *,
        focus_xy: Optional[tuple[int, int]] = None,
        displays: Sequence[Any] = (),
    ) -> bool:
        """Detect subtle UI changes (single digits, button highlights) missed by sparse point-sampling."""
        if before_img is None or after_img is None:
            return False
        if before_img is after_img:
            return False
        try:
            b_rgb = before_img.convert("RGB")
            a_rgb = after_img.convert("RGB")
            if b_rgb.size != a_rgb.size or b_rgb.size[0] <= 0 or b_rgb.size[1] <= 0:
                return b_rgb.size != a_rgb.size

            # 1) Whole-frame box-averaged 96x54 grid (averages every pixel instead of sparse point sampling)
            gb = b_rgb.resize((96, 54), Image.Resampling.BOX)
            ga = a_rgb.resize((96, 54), Image.Resampling.BOX)
            pb, pa = gb.tobytes(), ga.tobytes()
            changed_cells = 0
            for idx in range(0, len(pb), 3):
                if (
                    abs(pb[idx] - pa[idx]) >= 8
                    or abs(pb[idx + 1] - pa[idx + 1]) >= 8
                    or abs(pb[idx + 2] - pa[idx + 2]) >= 8
                ):
                    changed_cells += 1
                    if changed_cells >= 4:
                        return True

            # 2) High-detail local patch around target click point if known
            if focus_xy is not None and displays:
                u = compute_union_bounds(displays)
                if u and u.get("width", 0) > 0 and u.get("height", 0) > 0:
                    iw, ih = b_rgb.size
                    fx = int(((focus_xy[0] - u["x"]) / float(u["width"])) * iw)
                    fy = int(((focus_xy[1] - u["y"]) / float(u["height"])) * ih)
                    x0, y0 = max(0, fx - 120), max(0, fy - 120)
                    x1, y1 = min(iw, fx + 120), min(ih, fy + 120)
                    if (x1 - x0) >= 16 and (y1 - y0) >= 16:
                        cb = b_rgb.crop((x0, y0, x1, y1)).resize((32, 32), Image.Resampling.BOX).tobytes()
                        ca = a_rgb.crop((x0, y0, x1, y1)).resize((32, 32), Image.Resampling.BOX).tobytes()
                        local_diff = sum(
                            1
                            for idx in range(0, len(cb), 3)
                            if abs(cb[idx] - ca[idx]) >= 9
                            or abs(cb[idx + 1] - ca[idx + 1]) >= 9
                            or abs(cb[idx + 2] - ca[idx + 2]) >= 9
                        )
                        if local_diff >= 3:
                            return True
        except Exception:
            return False
        return False

    @staticmethod
    def _normalize_step(step: Mapping[str, Any]) -> tuple[str, dict[str, Any], str]:
        """Map ``step`` dict into (canonical_tool_name, tool_args, effective_target_query)."""
        raw_verb = str(step.get("verb") or step.get("action") or "click").strip().lower()
        ref_id = _normalize_ref_id(step.get("ref_id"))
        target_q = str(step.get("target_query") or step.get("target") or "").strip()
        role_hint = str(step.get("role_hint") or "").strip()
        ordinal = str(step.get("ordinal") or "").strip()
        text_val = str(step.get("text") or "")
        keys_val = str(step.get("keys") or "").strip()
        ann_kind = str(step.get("annotation_kind") or step.get("kind") or "arrow").strip().lower()
        direction = str(step.get("direction") or "down").strip().lower()
        amount = int(step.get("amount") or 3)

        if ref_id:
            eff_query = ref_id
        else:
            parts: list[str] = []
            if ordinal and ordinal.lower() not in target_q.lower().split():
                parts.append(ordinal)
            if target_q:
                parts.append(target_q)
            if role_hint and role_hint.lower() not in target_q.lower():
                parts.append(role_hint)
            eff_query = " ".join(p for p in parts if p).strip()

        if raw_verb in ("click", "double", "double_click", "right", "right_click", "move", "hover"):
            act_map = {
                "click": "click",
                "double": "double_click",
                "double_click": "double_click",
                "right": "right_click",
                "right_click": "right_click",
                "move": "move",
                "hover": "move",
            }
            args: dict[str, Any] = {"action": act_map[raw_verb]}
            if eff_query:
                args["target"] = eff_query
            return "click", args, eff_query

        if raw_verb in ("draw", "annotate", "annotate_screen", "highlight", "point", "circle"):
            k = ann_kind if raw_verb in ("draw", "annotate", "annotate_screen") else (
                "circle" if raw_verb == "circle" else ("box" if raw_verb == "highlight" else "arrow")
            )
            args = {"kind": k}
            if eff_query:
                args["target"] = eff_query
            if text_val:
                args["text"] = text_val
            if step.get("step_number") is not None:
                args["step"] = int(step["step_number"])
            return "annotate_screen", args, eff_query

        if raw_verb == "clear_annotations":
            return "clear_annotations", {}, ""

        if raw_verb in ("type", "type_text"):
            args = {"text": text_val}
            if eff_query:
                args["target"] = eff_query
            return "type_text", args, eff_query

        if raw_verb == "fill":
            return "fill", {"target": eff_query, "text": text_val, "keys": keys_val}, eff_query

        if raw_verb in ("key", "press", "press_keys", "hotkey"):
            return "press_keys", {"keys": keys_val}, eff_query

        if raw_verb == "scroll":
            args = {"direction": direction, "amount": amount}
            if eff_query:
                args["target"] = eff_query
            return "scroll", args, eff_query

        if raw_verb in ("find", "locate", "inspect"):
            return "find", {"target": eff_query}, eff_query

        if raw_verb in ("check", "verify"):
            q = str(step.get("question") or "").strip() or text_val or target_q or eff_query
            return "check", {"question": q}, q

        if raw_verb in ("drag", "drag_to"):
            to_ref_id = _normalize_ref_id(step.get("to_ref_id"))
            to_target_q = str(step.get("to_target_query") or step.get("to_target") or "").strip()
            to_eff = to_ref_id or to_target_q
            dur_ms = int(step.get("duration_ms") or step.get("ms") or 350)
            args = {"duration_ms": max(40, dur_ms)}
            if eff_query:
                args["target"] = eff_query
            if to_eff:
                args["to_target"] = to_eff
            for coord_k in ("from_x", "from_y", "to_x", "to_y"):
                if step.get(coord_k) is not None:
                    args[coord_k] = int(step[coord_k])
            return "drag", args, eff_query

        if raw_verb == "navigate":
            url_val = str(step.get("url") or "").strip()
            if not url_val and text_val.strip().startswith(("http://", "https://")):
                url_val = text_val.strip()
            elif not url_val and target_q.startswith(("http://", "https://")):
                url_val = target_q
            nav_target = target_q or eff_query or url_val or text_val.strip()
            args = {
                "target": nav_target,
                "name": nav_target,
                "browser": str(step.get("browser") or ""),
            }
            if url_val:
                args["url"] = url_val
            return "navigate", args, nav_target

        if raw_verb in ("activate_browser_tab", "select_browser_tab"):
            match_val = str(step.get("match") or target_q or eff_query or text_val).strip()
            if ordinal and ordinal.lower() not in match_val.lower().split():
                match_val = f"{match_val} {ordinal}".strip()
            browser_val = canonical_browser_name(str(step.get("browser") or ""))
            expect_u = bool(step.get("expect_unique", True))
            canon_tool = "activate_browser_tab" if raw_verb == "activate_browser_tab" else "select_browser_tab"
            return (
                canon_tool,
                {
                    "name": match_val,
                    "match": match_val,
                    "browser": browser_val,
                    "expect_unique": expect_u,
                },
                match_val,
            )

        if raw_verb == "focus_window":
            return "focus_window", {"process_name": target_q or eff_query}, (target_q or eff_query)

        if raw_verb == "launch_app":
            return "launch_app", {"executable": target_q or eff_query}, (target_q or eff_query)

        if raw_verb == "wait":
            return "wait", {"ms": int(step.get("ms") or step.get("duration_ms") or 250)}, ""

        return raw_verb, {"target": eff_query}, eff_query

    @staticmethod
    def _try_tree_first_check(
        question: str,
        *,
        pre_fg: Mapping[str, Any],
        ax_elements: Sequence[AXElement],
        browser_tabs: Sequence[Mapping[str, Any]],
    ) -> Optional[tuple[str, str]]:
        """Attempt to answer a read-only ``check`` question deterministically from AX tree + browser tabs + foreground state."""
        q_raw = (question or "").strip()
        if not q_raw:
            return None
        q_low = q_raw.lower()
        q_words = _norm_words(q_raw)
        if not q_words:
            return None

        # Visual-only pixel questions (colors, icons, visual appearance, layout aesthetics) must use Stage 2 Vision
        visual_only_markers = (
            "color", "colour", "red", "green", "blue", "yellow", "orange", "white", "black", "dark", "light",
            "highlighted", "screenshot look", "blurry", "overlapping", "icon next to", "pixel", "background",
        )
        if any(m in q_low for m in visual_only_markers):
            return None

        fg_owner = str(pre_fg.get("frontmost_owner") or "").strip()
        fg_title = str(pre_fg.get("window_title") or "").strip()

        # 1) Browser tab state / active tab / positional ("third from left") questions
        if browser_tabs and any(w in q_low for w in ("tab", "mailshot", "brave", "chrome", "browser", "active", "selected", "open")):
            active_tabs = [t for t in browser_tabs if t.get("selected")]
            active_summary = (
                f"Active tab is #{active_tabs[0]['index_from_left']} {active_tabs[0]['title']!r}"
                if active_tabs
                else "No selected tab reported"
            )
            all_summary = ", ".join(
                f"#{t['index_from_left']} {t['title']!r}{'*' if t.get('selected') else ''}"
                for t in list(browser_tabs)[:8]
            )
            # Check if asking WHICH/WHAT tab is active or third from left
            from distr.core.agent.services.live.browser_tabs import Tab, _extract_tab_query_and_ordinal

            clean_subj, ord_hint = _extract_tab_query_and_ordinal(
                re.sub(
                    r"\b(?:is|are|was|were|whether|does|do|has|have|what|which|who|currently|right|now|open|opened|visible|present|showing|shown|make|made)\b",
                    " ",
                    q_raw,
                    flags=re.IGNORECASE,
                )
            )
            tab_objs = [
                Tab(
                    tuple(t.get("window_target") or (0, 0)),
                    str(t.get("title") or ""),
                    tuple(t["point"]) if isinstance(t.get("point"), (list, tuple)) and len(t["point"]) == 2 else None,
                    bool(t.get("selected")),
                )
                for t in browser_tabs
            ]
            if clean_subj or ord_hint is not None:
                matched_tab, _err, _cands = resolve_with_candidates(tab_objs, f"{clean_subj} {ord_hint or ''}".strip() if clean_subj else q_raw)
                if matched_tab is None and clean_subj:
                    matched_tab, _err, _cands = resolve_with_candidates(tab_objs, clean_subj)
                if matched_tab is not None:
                    matched_meta = next(
                        (t for t in browser_tabs if t.get("title") == matched_tab.title and bool(t.get("selected")) == matched_tab.selected),
                        None,
                    )
                    pos_idx = int((matched_meta or {}).get("index_from_left") or 0)
                    asks_active = any(w in q_low for w in ("active", "selected", "current", "focused", "front"))
                    asks_position_only = (ord_hint is not None and not asks_active and any(w in q_low for w in ("third", "first", "second", "fourth", "fifth", "left", "position")))
                    if asks_active:
                        is_sel = bool(matched_tab.selected)
                        if ord_hint is not None and ord_hint > 0 and pos_idx != ord_hint:
                            return (
                                "no",
                                f"Tab {matched_tab.title!r} is at position #{pos_idx} (expected #{ord_hint}), selected={is_sel}. Tabs: {all_summary}.",
                            )
                        return (
                            "yes" if is_sel else "no",
                            f"Tab {matched_tab.title!r} (#{pos_idx} from left) selected={is_sel}. {active_summary}.",
                        )
                    if asks_position_only and ord_hint is not None and ord_hint > 0:
                        ok_pos = (pos_idx == ord_hint)
                        return (
                            "yes" if ok_pos else "no",
                            f"Tab {matched_tab.title!r} is #{pos_idx} from left (selected={matched_tab.selected}). Tabs: {all_summary}.",
                        )
                    return (
                        "yes",
                        f"Tab {matched_tab.title!r} is open at #{pos_idx} from left (selected={matched_tab.selected}). {active_summary}.",
                    )
                elif clean_subj and "tab" in q_low:
                    return (
                        "no",
                        f"No open browser tab matched {clean_subj!r}. Open tabs: {all_summary}.",
                    )
            if re.search(r"\b(?:which|what)\b.*\b(?:tab|tabs)\b", q_low):
                return ("yes", f"{active_summary}. Open tabs left-to-right: {all_summary}.")

        # 2) Foreground application / focused window questions
        if any(p in q_low for p in ("frontmost", "foreground", "focused window", "active window", "active app", "front window", "what app", "which app", "what window", "which window")):
            if re.search(r"\b(?:what|which)\b", q_low):
                if fg_owner:
                    return ("yes", f"Frontmost app is {fg_owner!r} (window {fg_title!r}).")
            for cand_app in ("brave browser", "brave", "google chrome", "chrome", "finder", "calculator", "safari", "notes", "cursor", "antigravity", "mailshot"):
                if cand_app in q_low and fg_owner:
                    matches_fg = (cand_app in fg_owner.lower()) or (cand_app in fg_title.lower())
                    return (
                        "yes" if matches_fg else "no",
                        f"Frontmost window is {fg_owner!r} ({fg_title!r}).",
                    )

        # 3) Named AX control presence/visibility questions (only answer deterministically when AX tree has elements and yields a high-confidence unique match)
        if ax_elements:
            stripped_q = re.sub(
                r"\b(?:is|are|can|you|see|whether|there|the|a|an|visible|present|shown|showing|displayed|on|screen|in|window|currently|now|open|opened)\b",
                " ",
                q_raw,
                flags=re.IGNORECASE,
            ).strip()
            subj_words = [w for w in _norm_words(stripped_q) if w not in {"button", "tab", "field", "row", "link", "menu"}]
            if subj_words:
                hit, m_status, _cands = rank_ax_elements(ax_elements, stripped_q)
                if hit is not None and m_status == "unique":
                    el, sc = hit
                    el_w = set(_norm_words(el.label))
                    if sc >= 2.2 and all(any(ew == sw or ew.startswith(sw) for ew in el_w) for sw in subj_words):
                        return (
                            "yes",
                            f"AX tree confirmed {el.role} {el.label!r} at ({el.x}, {el.y}) in {el.owner or fg_owner or 'window'}.",
                        )

        return None

    async def _run_post_verifier(
        self,
        *,
        condition: str,
        tool_name: str,
        target_label: str,
        target_role: str = "",
        action_ok: bool,
        visual_changed: bool,
        text_verified: bool,
        is_annotation: bool,
        post_img: Optional[Image.Image],
        pre_fg: Optional[Mapping[str, Any]] = None,
        post_fg: Mapping[str, Any],
        verifier_token_box: list[int],
        pre_ax_pairs: Optional[set[tuple[str, str]]] = None,
        post_ax_elements: Optional[Sequence[AXElement]] = None,
    ) -> tuple[str, str]:
        """Return (goal_verified: 'yes'|'no'|'unverified', detail: str)."""
        if not action_ok:
            return "no", "Transport or OS action execution returned ok=False."

        if tool_name in ("find", "clear_annotations", "wait"):
            return "yes", f"Non-mutating {tool_name} completed."

        if is_annotation:
            if visual_changed:
                return "yes", f"Overlay annotation rendered on target {target_label!r}."
            return "no", "Annotation overlay state did not change."

        # Finding 2: Post-action foreground owner mismatch on non-app-switching actions
        # must NEVER be recorded as verified (applies to every targeting source: tree, ANE, vision).
        pre_owner = str((pre_fg or {}).get("frontmost_owner") or "").strip()
        post_owner = str(post_fg.get("frontmost_owner") or "").strip()
        post_title = str(post_fg.get("window_title") or "").strip()
        if (
            tool_name in ("click", "double_click", "right_click", "type_text", "fill", "press_keys", "scroll", "drag")
            and pre_owner
            and post_owner
            and pre_owner.casefold() != post_owner.casefold()
        ):
            return (
                "no",
                f"Unexpected foreground window after {tool_name}: expected {pre_owner!r}, "
                f"got {post_owner!r}" + (f" ({post_title})" if post_title else "") + ".",
            )

        # Mutating desktop action without any visual change or text/AX readback cannot claim verified!
        if tool_name in ("click", "type_text", "fill", "press_keys", "scroll", "drag", "navigate") and not visual_changed and not text_verified:
            return "no", f"Action {tool_name} dispatched, but target window did not visually change (visual_changed=False)."

        cond = (condition or "").strip()

        # Finding 1A: Clicking an AXTextField (e.g. browser address bar) produces a focus ring
        # visual change, which is NEVER proof that a non-text-field goal (like opening an email) succeeded.
        _TEXT_FIELD_ROLES = {"AXTextField", "AXComboBox", "AXSearchField", "AXTextArea"}
        _WANTS_TEXT_FIELD_RE = re.compile(r"(?i)\b(search\s*bar|address\s*bar|url\s*bar|text\s*field|input|search\s*box|field\s+focused|cursor\s+in)\b")
        if (
            tool_name == "click"
            and target_role in _TEXT_FIELD_ROLES
            and cond
            and not _WANTS_TEXT_FIELD_RE.search(cond)
        ):
            return (
                "no",
                f"Clicked text field {target_label!r} ({target_role}); a focus ring visual change does not demonstrate {cond!r}.",
            )

        if self._verifier_caller is not None:
            evidence_payload = {
                "condition": cond,
                "tool": tool_name,
                "target": target_label,
                "visual_changed": visual_changed,
                "text_verified": text_verified,
                "window_owner": post_fg.get("frontmost_owner", ""),
                "window_title": post_fg.get("window_title", ""),
            }
            res = self._verifier_caller(post_img, evidence_payload)
            if inspect.isawaitable(res):
                res = await res
            usage: Mapping[str, Any] = {}
            if isinstance(res, tuple) and len(res) == 2:
                raw_reply, usage = res[0], (res[1] if isinstance(res[1], Mapping) else {})
            else:
                raw_reply = res
            verifier_token_box[0] += int(usage.get("tokens_in") or (1290 if post_img is not None else 140))
            verifier_token_box[1] += int(usage.get("tokens_out") or 24)
            parsed = raw_reply if isinstance(raw_reply, Mapping) else _parse_json_object(str(raw_reply or ""))
            if isinstance(parsed, Mapping):
                gv_raw = parsed.get("goal_verified", parsed.get("answer"))
                if isinstance(gv_raw, bool):
                    gv = "yes" if gv_raw else "no"
                else:
                    gv = str(gv_raw or "unverified").strip().lower()
                if gv == "unclear" or gv not in ("yes", "no", "unverified"):
                    gv = "unverified"
                det = str(parsed.get("detail") or f"Verifier returned {gv} for {cond!r}.").strip()
                return gv, det

        if text_verified and tool_name in ("type_text", "fill", "activate_browser_tab", "select_browser_tab", "navigate", "focus_window"):
            return (
                "yes",
                f"Deterministic AX state readback verified {tool_name} on {target_label or post_fg.get('frontmost_owner') or 'target'}.",
            )

        # Finding 1B: Never treat raw `visual_changed` alone as proof that a semantic view/content
        # condition (e.g. opening an email/thread/detail view/inbox, showing a sender, loading a page)
        # was satisfied.
        _SEMANTIC_OUTCOME_RE = re.compile(
            r"(?i)\b(detail\s+view|thread|conversation|email|message|inbox|sender|subject|body|"
            r"shows?|displays?|loaded|navigated|is\s+visible|appears|switched\s+to|"
            r"open(?:ed|s)?\s+(?:the\s+|an?\s+|top\s+|first\s+)?(?:email|thread|message|row|tab|page|link|view|detail|inbox))\b"
        )
        requires_semantic_proof = bool(cond and _SEMANTIC_OUTCOME_RE.search(cond) and tool_name not in ("scroll",))

        # Deterministic post-state AX semantic verification for email thread view / inbox list view
        if requires_semantic_proof and post_ax_elements:
            post_web = [e for e in post_ax_elements if "AXWebArea" in (e.tree_path or "") or e.is_frontmost]
            post_btn_labels = {str(e.label or "").strip().casefold() for e in post_web if e.role == "AXButton"}
            post_chk_labels = {str(e.label or "").strip().casefold() for e in post_web if e.role == "AXCheckBox"}
            post_headings = [str(e.label or "").strip() for e in post_web if e.role == "AXHeading" and str(e.label or "").strip()]
            post_emails = [
                str(e.label or "").strip()
                for e in post_web
                if e.role == "AXStaticText" and "@" in str(e.label or "") and "." in str(e.label or "")
            ]
            wants_thread = bool(
                re.search(r"(?i)\b(thread|detail\s+view|conversation|email.*open|open.*email|opened.*email|message.*open|open.*message|sender)\b", cond)
            )
            wants_inbox = bool(
                re.search(r"(?i)\b(inbox\s+list|return(?:ed)?\s+to\s+(?:the\s+)?inbox|back\s+in\s+(?:the\s+)?inbox|inbox\s+is\s+(?:open|visible|shown))\b", cond)
            )
            if wants_thread and not wants_inbox:
                thread_ctrl_hits = sorted(post_btn_labels & {"back", "reply", "reply all", "forward", "read summary", "mark as unread", "print"})
                has_select_all = "select all messages" in post_chk_labels
                if len(thread_ctrl_hits) >= 2 and not has_select_all:
                    subj_txt = post_headings[0] if post_headings else ""
                    sender_txt = post_emails[0] if post_emails else ""
                    return (
                        "yes",
                        f"Post-state AX thread view verified (controls={thread_ctrl_hits[:4]}"
                        + (f", subject={subj_txt!r}" if subj_txt else "")
                        + (f", sender={sender_txt!r}" if sender_txt else "")
                        + ").",
                    )
            elif wants_inbox:
                has_inbox_markers = (
                    "select all messages" in post_chk_labels
                    or ("refresh" in post_btn_labels and "summarize all" in post_btn_labels)
                    or any(
                        e.role in ("AXRow", "AXListItem", "AXButton")
                        and e.width >= 400
                        and 32 <= e.height <= 140
                        and len(str(e.label or "").strip()) >= 20
                        for e in post_web
                    )
                )
                if has_inbox_markers and "reply" not in post_btn_labels:
                    return ("yes", "Post-state AX inbox list view verified (inbox controls/rows present).")

        if visual_changed and not requires_semantic_proof:
            return (
                "yes",
                f"Verified window visual state change on {post_fg.get('frontmost_owner') or 'target window'}"
                + (f" ({post_fg.get('window_title')})" if post_fg.get("window_title") else "")
                + ".",
            )

        if post_img is not None and cond and self._vision_caller is not None:
            v_prompt = (
                f'Look at this post-action screenshot and verify: "{cond}". '
                'Reply ONLY with JSON: {"answer": "yes"|"no"|"unverified", "detail": "<under 18 words>"}.'
            )
            for v_attempt in range(3):
                eff_vp = (
                    v_prompt
                    if v_attempt == 0
                    else ("RETRY AFTER EMPTY RESPONSE: Return non-empty JSON immediately.\n\n" + v_prompt)
                )
                raw_v = self._vision_caller(post_img, eff_vp)
                if inspect.isawaitable(raw_v):
                    raw_v = await raw_v
                reply_v = str((raw_v[0] if isinstance(raw_v, tuple) else raw_v) or "").strip()
                if reply_v:
                    verifier_token_box[0] += 1290 + estimate_text_tokens(eff_vp)
                    verifier_token_box[1] += estimate_text_tokens(reply_v)
                    parsed_v = _parse_json_object(reply_v)
                    if isinstance(parsed_v, Mapping):
                        ans = str(parsed_v.get("answer") or "unverified").strip().lower()
                        if ans == "unclear" or ans not in ("yes", "no", "unverified"):
                            ans = "unverified"
                        det = str(parsed_v.get("detail") or "").strip() or f"Vision verifier returned {ans}."
                        return ans, det
                    return "unverified", f"Verifier returned non-JSON output ({reply_v[:80]}); do not blindly retry."
                if v_attempt < 2:
                    await asyncio.sleep(0.08 * (v_attempt + 1))
            return "vision_unavailable", "Vision verifier returned empty response after 3 attempts (2 bounded retries); do not blindly retry."

        if requires_semantic_proof:
            return (
                "no",
                f"Visual change observed on {post_fg.get('frontmost_owner') or 'target window'}, "
                f"but post-state evidence did not demonstrate success condition {cond!r}.",
            )

        return "unverified", "Verifier could not confirm post-action success condition from AX or visual state; do not blindly retry."

    def act_sync(
        self,
        *,
        step: Mapping[str, Any],
        run_id: str = "",
        goal: Any = None,
        verify_condition: str = "",
        request_frame: bool = False,
    ) -> dict[str, Any]:
        """Synchronous wrapper around ``act()`` safe to call from worker threads."""
        return asyncio.run(
            self.act(
                step=step,
                run_id=run_id,
                goal=goal,
                verify_condition=verify_condition,
                request_frame=request_frame,
            )
        )

    async def act(
        self,
        *,
        step: Mapping[str, Any],
        run_id: str = "",
        goal: Any = None,
        verify_condition: str = "",
        request_frame: bool = False,
    ) -> dict[str, Any]:
        """Execute or refuse one atomic Orchestrator instruction and return a structured result."""
        t0 = time.monotonic()
        vision_tokens = [0, 0]    # [in, out] inside Stage 2 vision grounder
        verifier_tokens = [0, 0]  # [in, out] inside post-action verifier
        phase_timings: dict[str, float] = {
            "precondition_and_foreground_ms": 0.0,
            "frame_capture_ms": 0.0,
            "tree_acquisition_and_serialization_ms": 0.0,
            "tree_collection_ms": 0.0,
            "model_call_ms": 0.0,
            "vision_grounder_ms": 0.0,
            "safety_gate_ms": 0.0,
            "dispatch_ms": 0.0,
            "input_action_ms": 0.0,
            "post_action_settle_ms": 0.0,
            "verifier_ms": 0.0,
            "verification_ms": 0.0,
            "total_ms": 0.0,
        }
        with self._lock:
            step_was_cold = not self._warmed
        step_warm_state = "cold" if step_was_cold else "warm"

        ctx = self._get_or_create_run(run_id, goal, vision_token_box=vision_tokens)
        rec = ctx.recorder
        resolver = ctx.resolver
        control = ctx.control
        locked_goal = ctx.goal

        with self._lock:
            existing_stop = dict(ctx.budget_stop) if isinstance(ctx.budget_stop, Mapping) else None
            cur_steps = int(ctx.step_count)
            cur_spent = float(ctx.spent_usd)

        if existing_stop is None:
            if cur_spent >= self._max_run_cost_usd:
                existing_stop = build_budget_stop_report(
                    "max_cost_usd",
                    step_index=cur_steps,
                    spent_usd=cur_spent,
                    limit_value=self._max_run_cost_usd,
                    socket_cost_usd=0.0,
                    token_cost_usd=cur_spent,
                )
            elif cur_steps >= self._max_run_steps:
                existing_stop = build_budget_stop_report(
                    "max_steps",
                    step_index=cur_steps,
                    spent_usd=cur_spent,
                    limit_value=self._max_run_steps,
                    socket_cost_usd=0.0,
                    token_cost_usd=cur_spent,
                )
            if existing_stop is not None:
                with self._lock:
                    ctx.budget_stop = dict(existing_stop)
                try:
                    rec.note_budget_stop(existing_stop)
                    rec.finish_run(reason=str(existing_stop["reason"]))
                except Exception:
                    pass

        if existing_stop is not None:
            budget_elapsed = round((time.monotonic() - t0) * 1000.0, 2)
            phase_timings["precondition_and_foreground_ms"] = budget_elapsed
            phase_timings["total_ms"] = budget_elapsed
            return {
                "run_id": ctx.run_id,
                "step_index": cur_steps,
                "ok": False,
                "acted": False,
                "status": "refused_budget_exceeded",
                "budget_stop": existing_stop,
                "post_state": {
                    "visual_changed": False,
                    "state_changed": False,
                    "goal_verified": "no",
                    "detail": str(existing_stop["reason"]),
                },
                "next_step": {
                    "action": "stop_and_report_budget_ceiling",
                    "tool": None,
                    "reason": str(existing_stop["reason"]),
                },
                "orchestrator_directive": f"HARD_STOP: {existing_stop['reason']}",
                "telemetry": {
                    "tree_tokens": 0,
                    "image_tokens": 0,
                    "structured_result_tokens": 0,
                    "actuator_vision_tokens_in": 0,
                    "actuator_vision_tokens_out": 0,
                    "actuator_verifier_tokens_in": 0,
                    "actuator_verifier_tokens_out": 0,
                    "latency_ms": budget_elapsed,
                    "warm_state": step_warm_state,
                    "cold_start": step_was_cold,
                    "phase_timings_ms": dict(phase_timings),
                },
            }

        with self._lock:
            self._active_run_id = ctx.run_id
            ctx.interrupted_flag = False

        # Poll physical pointer position before starting to detect human mouse movement since last step
        cur_ptr = self._read_pointer_pos()
        if cur_ptr is not None and ctx.step_count > 0:
            self.mouse_yield.observe_pointer(cur_ptr[0], cur_ptr[1])

        tool_name, tool_args, eff_query = self._normalize_step(step)
        raw_verb = str(step.get("verb") or tool_name).strip().lower()
        is_mutating = raw_verb in _MUTATING_VERBS or tool_name in (
            "click",
            "type_text",
            "fill",
            "press_keys",
            "scroll",
            "drag",
            "navigate",
            "activate_browser_tab",
            "select_browser_tab",
            "launch_app",
        )
        is_annotation = tool_name in ("annotate_screen", "clear_annotations")

        t_pre0 = time.monotonic()
        pre_fg = await asyncio.to_thread(self._inspect_foreground)
        phase_timings["precondition_and_foreground_ms"] += (time.monotonic() - t_pre0) * 1000.0
        now_mono = time.monotonic()
        idle_s = (now_mono - ctx.last_step_mono) if ctx.last_step_mono > 0 else 0.0
        has_stale_trigger = (ctx.step_count > 0 and idle_s >= self._stale_idle_threshold_s) or ctx.human_intervened

        observed_context: Optional[dict[str, Any]] = None
        if has_stale_trigger:
            observed_context = {
                "frontmost_owner": pre_fg["frontmost_owner"],
                "window_title": pre_fg["window_title"],
                "human_intervened": bool(ctx.human_intervened),
                "idle_seconds": round(idle_s, 2),
            }

        t_cap0 = time.monotonic()
        cap_fn = self._build_frame_capturer()
        pre_raw = await asyncio.to_thread(cap_fn) if cap_fn is not None else None
        pre_img, pre_secure_rects = self._decode_pil(pre_raw)
        if pre_img is not None:
            union_b_pre = compute_union_bounds(self.displays)
            if union_b_pre:
                self.annotation_state.update_backdrop_frame(pre_img, display_bounds=union_b_pre)
        phase_timings["frame_capture_ms"] += (time.monotonic() - t_cap0) * 1000.0

        step_handle = await asyncio.to_thread(
            rec.begin_step,
            tool_name if tool_name != "fill" else "type_text",
            {**tool_args, "step_verb": raw_verb},
            request_or_subgoal=f"{raw_verb} {eff_query}".strip(),
            believed_screen_state={
                "frontmost_owner": pre_fg["frontmost_owner"],
                "window_title": pre_fg["window_title"],
                "expected_window_owner": str(step.get("expected_window_owner") or ctx.last_foreground_owner or ""),
                "expected_window_title": str(step.get("expected_window_title") or ctx.last_foreground_title or ""),
            },
            pre_frame_image=pre_raw if pre_raw is not None else pre_img,
        )

        # Per-step cached AX tree + browser tab snapshot so a single step never scans AX twice before acting
        step_ax_cache: dict[str, Any] = {
            "loaded": False,
            "elements": (),
            "tabs": [],
            "tree_tokens": 0,
            "scene_graph_hit": False,
            "attempt_info": {
                "attempted": False,
                "element_count": 0,
                "tab_count": 0,
                "fallback_reason": "",
            },
        }
        step_action_receipt_ms: list[float] = [0.0]

        async def _ensure_step_tree(preferred_owner: str = "", browser_hint: str = "") -> tuple[tuple[AXElement, ...], list[dict[str, Any]]]:
            if step_ax_cache["loaded"]:
                return step_ax_cache["elements"], step_ax_cache["tabs"]
            t_ax0 = time.monotonic()
            ax_fn = self._ax_collector or collect_macos_ax_elements
            els: tuple[AXElement, ...] = ()
            tabs_meta: list[dict[str, Any]] = []
            sg_owner = (preferred_owner or str(pre_fg.get("frontmost_owner") or "")).strip()
            sg_title = str(pre_fg.get("window_title") or "").strip()
            cached_snap = self._scene_graph.get_fresh(owner=sg_owner, window_title=sg_title)
            if cached_snap is not None and cached_snap.elements:
                els = cached_snap.elements
                step_ax_cache["scene_graph_hit"] = True
            else:
                try:
                    if ax_fn is collect_macos_ax_elements:
                        is_check_only = (tool_name == "check")
                        raw_els = await asyncio.to_thread(
                            collect_macos_ax_elements,
                            self.displays,
                            max_windows=3 if is_check_only else 4,
                            max_nodes_per_window=140 if is_check_only else 200,
                            frontmost_max_nodes=600 if is_check_only else 900,
                            max_elapsed_s=0.55 if is_check_only else 0.75,
                            preferred_owner=preferred_owner,
                        )
                    else:
                        raw_els = await asyncio.to_thread(ax_fn, self.displays)
                    els = tuple(raw_els or ())
                    if els and sg_owner:
                        self._scene_graph.update(owner=sg_owner, window_title=sg_title, elements=els)
                except Exception as exc:
                    step_ax_cache["attempt_info"]["fallback_reason"] = f"ax_error:{type(exc).__name__}"
            if control is not None and (
                tool_name in ("activate_browser_tab", "select_browser_tab", "navigate", "check")
                or browser_hint
                or pre_fg.get("frontmost_owner") in BROWSERS
            ):
                try:
                    tabs_meta = await asyncio.to_thread(describe_tabs_for_tree, control, browser_hint)
                except Exception:
                    tabs_meta = []
            compact_summary = {
                "frontmost": {
                    "owner": pre_fg.get("frontmost_owner", ""),
                    "title": pre_fg.get("window_title", ""),
                },
                "tabs": [
                    {"i": t["index_from_left"], "t": t["title"][:48], "sel": t["selected"]}
                    for t in tabs_meta[:12]
                ],
                "ax_top": [
                    {"r": e.role, "l": e.label[:40]}
                    for e in els[:32]
                    if e.label or e.role
                ],
            }
            has_tree_signal = bool(els or tabs_meta or pre_fg.get("frontmost_owner") or pre_fg.get("window_title"))
            tok_est = estimate_text_tokens(json.dumps(compact_summary, ensure_ascii=False)) if has_tree_signal else 0
            dt_ms = (time.monotonic() - t_ax0) * 1000.0
            phase_timings["tree_acquisition_and_serialization_ms"] += dt_ms
            step_ax_cache["loaded"] = True
            step_ax_cache["elements"] = els
            step_ax_cache["tabs"] = tabs_meta
            step_ax_cache["tree_tokens"] = tok_est
            step_ax_cache["attempt_info"] = {
                "attempted": True,
                "element_count": len(els),
                "tab_count": len(tabs_meta),
                "fallback_reason": step_ax_cache["attempt_info"].get("fallback_reason") or "",
            }
            return els, tabs_meta

        def _build_default_refusal_next_step(
            *,
            status_val: str,
            disagreement_val: Optional[Mapping[str, Any]],
            contradicted_val: Optional[Mapping[str, Any]],
            cands_val: Sequence[Mapping[str, Any]],
            near_misses_val: Sequence[Mapping[str, Any]],
            scroll_val: Optional[Mapping[str, Any]],
            available_tabs_val: Sequence[str] = (),
        ) -> Optional[dict[str, Any]]:
            """Construct a structured, machine-readable recovery directive for any refusal where one exists."""
            goal_dict = locked_goal.to_dict()
            if status_val == "refused_disagreement" and isinstance(disagreement_val, Mapping):
                reason_code = str(disagreement_val.get("reason") or "")
                if reason_code == "unexpected_foreground_window":
                    want_app = str(disagreement_val.get("expected_app") or exp_owner or step.get("expected_window_owner") or step.get("expected_window_title") or "").strip()
                    if want_app:
                        return {
                            "action": "call_tool",
                            "tool": "base_jump_act",
                            "reason": f"Bring {want_app!r} to the foreground first, then execute {raw_verb!r}.",
                            "arguments": {
                                "run_id": ctx.run_id,
                                "goal": goal_dict,
                                "step": {
                                    "verb": "focus_window",
                                    "target_query": want_app,
                                },
                                "verify_condition": f"{want_app} is frontmost",
                                "request_frame": False,
                            },
                            "then_retry_step": dict(step),
                        }
                if reason_code == "stale_precondition_ui_changed":
                    want_app = str(step.get("expected_window_owner") or "").strip()
                    cur_app = str(pre_fg.get("frontmost_owner") or "").strip()
                    next_s = (
                        {"verb": "focus_window", "target_query": want_app, "rebase": True}
                        if (want_app and cur_app and want_app.casefold() != cur_app.casefold())
                        else {**dict(step), "rebase": True}
                    )
                    return {
                        "action": "call_tool",
                        "tool": "base_jump_act",
                        "reason": "Rebase on the live foreground window before mutating.",
                        "arguments": {
                            "run_id": ctx.run_id,
                            "goal": goal_dict,
                            "step": next_s,
                            "verify_condition": verify_condition or locked_goal.success_condition,
                            "request_frame": False,
                        },
                    }
                if reason_code == "target_occluded_by_overlapping_window":
                    tgt_owner = str(disagreement_val.get("target_owner") or "").strip()
                    if tgt_owner:
                        return {
                            "action": "call_tool",
                            "tool": "base_jump_act",
                            "reason": f"Target window {tgt_owner!r} is covered; focus {tgt_owner!r} first.",
                            "arguments": {
                                "run_id": ctx.run_id,
                                "goal": goal_dict,
                                "step": {"verb": "focus_window", "target_query": tgt_owner},
                                "verify_condition": f"{tgt_owner} is frontmost",
                                "request_frame": False,
                            },
                            "then_retry_step": dict(step),
                        }
                if reason_code == "modal_or_sheet_occluding_target":
                    blk = str(disagreement_val.get("blocking_surface") or "modal dialog")
                    return {
                        "action": "dismiss_or_address_modal",
                        "tool": "base_jump_act",
                        "reason": f"Dismiss or interact with blocking modal ({blk}) before targeting occluded controls.",
                        "arguments": {
                            "run_id": ctx.run_id,
                            "goal": goal_dict,
                            "step": {"verb": "key", "keys": "escape"},
                            "verify_condition": f"Blocking modal {blk} dismissed",
                            "request_frame": False,
                        },
                    }
                if reason_code == "shared_display_disconnected":
                    return {
                        "action": "ask_operator_to_reconnect_or_reselect_display",
                        "tool": None,
                        "reason": "An opted-in display disconnected; stop acting and inform the operator.",
                    }

            if status_val == "refused_ambiguous":
                ref_ids = [str(c.get("ref_id") or "") for c in cands_val if c.get("ref_id")]
                return {
                    "action": "disambiguate_by_ref_id_or_ask_one_question",
                    "tool": "base_jump_act",
                    "candidate_ref_ids": ref_ids,
                    "reason": "Select the unique @tN ref_id matching user context, or ask the operator ONE clarifying question.",
                    "arguments_template": {
                        "run_id": ctx.run_id,
                        "goal": goal_dict,
                        "step": {
                            "verb": raw_verb if raw_verb != "select_browser_tab" else "click",
                            "ref_id": ref_ids[0] if ref_ids else "@t1",
                        },
                        "verify_condition": verify_condition or locked_goal.success_condition,
                        "request_frame": False,
                    },
                }

            if status_val == "refused_missing":
                if available_tabs_val:
                    return {
                        "action": "select_from_available_tabs",
                        "tool": "base_jump_act",
                        "available_tabs": list(available_tabs_val)[:12],
                        "reason": "Target browser tab was not found; pick an exact title from available_tabs or focus the right browser.",
                        "arguments_template": {
                            "run_id": ctx.run_id,
                            "goal": goal_dict,
                            "step": {"verb": "select_browser_tab", "target_query": available_tabs_val[0]},
                            "verify_condition": f"{available_tabs_val[0]} tab is selected",
                            "request_frame": False,
                        },
                    }
                if near_misses_val:
                    nm0 = near_misses_val[0]
                    return {
                        "action": "select_near_miss_ref_or_refine_query",
                        "tool": "base_jump_act",
                        "near_miss_ref_ids": [str(m.get("ref_id") or "") for m in near_misses_val if m.get("ref_id")],
                        "reason": f"Exact match missing; inspect near_misses (closest: {nm0.get('label')!r} [{nm0.get('ref_id')}]).",
                        "arguments_template": {
                            "run_id": ctx.run_id,
                            "goal": goal_dict,
                            "step": {"verb": raw_verb, "ref_id": nm0.get("ref_id")},
                            "verify_condition": verify_condition or locked_goal.success_condition,
                            "request_frame": False,
                        },
                    }
                if isinstance(scroll_val, Mapping) and scroll_val.get("can_scroll_down"):
                    return {
                        "action": "call_tool",
                        "tool": "base_jump_act",
                        "reason": "Target not visible in current viewport and window can scroll down.",
                        "arguments": {
                            "run_id": ctx.run_id,
                            "goal": goal_dict,
                            "step": {"verb": "scroll", "direction": "down", "amount": 4},
                            "verify_condition": f"{eff_query or 'Target'} scrolled into view",
                            "request_frame": False,
                        },
                    }
                return {
                    "action": "check_foreground_window_or_ask_operator",
                    "tool": "base_jump_act",
                    "reason": "Target absent from AX tree and vision; verify the intended window is open and focused.",
                    "arguments": {
                        "run_id": ctx.run_id,
                        "goal": goal_dict,
                        "step": {"verb": "check", "text": "Which window and tabs are currently open in front?"},
                        "request_frame": False,
                    },
                }

            if status_val == "refused_goal_violation" and isinstance(contradicted_val, Mapping):
                allowed_list = list(contradicted_val.get("allowed_tools") or ())
                if allowed_list:
                    mapped_verb = "draw" if "annotate_screen" in allowed_list else ("check" if "check" in allowed_list else allowed_list[0])
                    return {
                        "action": "use_allowed_verb",
                        "tool": "base_jump_act",
                        "allowed_tools": allowed_list,
                        "reason": str(contradicted_val.get("suggested_correction") or "Use an action permitted by RunGoal."),
                        "arguments_template": {
                            "run_id": ctx.run_id,
                            "goal": goal_dict,
                            "step": {"verb": mapped_verb, "target_query": eff_query or locked_goal.target},
                            "request_frame": False,
                        },
                    }
                return {
                    "action": "ask_operator_or_choose_non_prohibited_action",
                    "tool": None,
                    "reason": str(contradicted_val.get("suggested_correction") or "Action is prohibited; ask the operator."),
                }

            if status_val in ("vision_unavailable", "refused_vision_empty"):
                return {
                    "action": "fallback_to_ax_tree_or_report_vision_failure",
                    "tool": "base_jump_act",
                    "reason": "Vision model returned empty output after bounded retries; use AX tree targeting/tab activation or report vision unavailable.",
                    "arguments": {
                        "run_id": ctx.run_id,
                        "goal": goal_dict,
                        "step": {"verb": "find", "target_query": eff_query or locked_goal.target},
                        "request_frame": False,
                    },
                }

            return None

        def _encode_optional_frame(img_obj: Optional[Image.Image], rects: Sequence[Any]) -> tuple[Optional[str], int]:
            if not request_frame or img_obj is None:
                return None, 0
            jpeg_bytes = encode_masked_video_frame(img_obj, secure_rects=rects or None)
            return base64.b64encode(jpeg_bytes).decode("ascii"), 1290

        # Lock-On (Phase 1) pre-dispatch hit-test lock result for this step (read by _finalize_response).
        step_lock_info: Optional[dict[str, Any]] = None
        # Lock-On (Pillar C) visual-servo fallback result for this step (read by _finalize_response).
        step_servo_info: Optional[dict[str, Any]] = None

        def _finalize_response(
            *,
            ok: bool,
            status: str,
            targeting_source: str,
            match_status: str,
            located_target: Optional[dict[str, Any]],
            candidates: list[dict[str, Any]],
            near_misses: list[dict[str, Any]],
            scroll_state: Optional[dict[str, Any]],
            contradicted_goal: Optional[dict[str, Any]],
            disagreement: Optional[dict[str, Any]],
            post_fg: Mapping[str, Any],
            visual_changed: bool,
            goal_verified: str,
            detail: str,
            post_raw_frame: Any,
            post_pil: Optional[Image.Image],
            post_rects: Sequence[Any],
            agent_behavior: str,
            goal_gate_record: Optional[Mapping[str, Any]] = None,
            acted: Optional[bool] = None,
            interrupted_info: Optional[dict[str, Any]] = None,
            next_step: Optional[dict[str, Any]] = None,
            available_tabs: Sequence[str] = (),
            vision_error: Optional[dict[str, Any]] = None,
            unverified_reason: str = "",
            failed_phase: str = "",
            resolution_reason: str = "",
            observation: Optional[dict[str, Any]] = None,
            tab_fields: Optional[Mapping[str, Any]] = None,
            unexpected_foreground: bool = False,
        ) -> dict[str, Any]:
            eff_acted = (
                bool(acted)
                if acted is not None
                else bool(ok and status in ("acted_verified", "acted_unverified"))
            )
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            phase_timings["tree_collection_ms"] = float(phase_timings.get("tree_acquisition_and_serialization_ms") or 0.0)
            phase_timings["input_action_ms"] = float(phase_timings.get("dispatch_ms") or 0.0)
            phase_timings["verification_ms"] = float(phase_timings.get("verifier_ms") or 0.0)
            phase_timings["model_call_ms"] = float(phase_timings.get("vision_grounder_ms") or 0.0) + (
                float(phase_timings.get("verifier_ms") or 0.0) if (verifier_tokens[0] > 0 or verifier_tokens[1] > 0) else 0.0
            )
            phase_timings["total_ms"] = elapsed_ms
            clean_phases = {k: round(float(v), 2) for k, v in phase_timings.items()}

            rec_res: dict[str, Any] = {
                "ok": ok,
                "status": status,
                "acted": eff_acted,
                "user_intervened": bool(status == "interrupted_by_user" or interrupted_info is not None),
                "state_changed": visual_changed,
                "visual_changed": visual_changed,
                "goal_verified": (goal_verified == "yes"),
                "verification": f"status={status};goal_verified={goal_verified}",
                "detail": detail,
                "error": "" if ok else detail,
            }
            if interrupted_info is not None:
                rec_res["interrupted"] = dict(interrupted_info)
            if vision_error is not None:
                rec_res["vision_error"] = dict(vision_error)
            if step_lock_info is not None:
                rec_res["lock"] = dict(step_lock_info)
            if step_servo_info is not None:
                rec_res["servo"] = dict(step_servo_info)
            if unexpected_foreground:
                rec_res["unexpected_foreground"] = True
            finished = rec.finish_step(
                step_handle,
                result=rec_res,
                post_frame_image=post_raw_frame if post_raw_frame is not None else post_pil,
                chosen_target_name=str((located_target or {}).get("label") or eff_query or ""),
                chosen_target_role=str((located_target or {}).get("role") or ""),
                selector_or_tree_path=str((located_target or {}).get("tree_path") or ""),
                targeting_source=targeting_source,
                target_match_status=match_status,
                candidate_count=len(candidates) if candidates else (1 if located_target else 0),
                candidates=candidates,
                agent_behavior=agent_behavior,
                guessed_on_ambiguity=False,
                vision_grounding_description=eff_query if targeting_source == "vision" else "",
                success_condition_checked=verify_condition or locked_goal.success_condition,
                goal_gate=goal_gate_record,
                verifier={
                    "state_changed": visual_changed,
                    "visual_changed": visual_changed,
                    "goal_verified": (goal_verified == "yes"),
                    "answer": goal_verified,
                    "detail": detail,
                    "tokens_in": verifier_tokens[0],
                    "tokens_out": verifier_tokens[1],
                },
                phase_timings_ms=clean_phases,
                warm_state=step_warm_state,
            )
            al = finished["action_log"]
            pre_f_meta = al.get("pre_action_frame") or {}
            post_f_meta = al.get("post_action_frame") or {}

            tree_payload_str = json.dumps(
                {"located_target": located_target, "candidates": candidates, "near_misses": near_misses},
                ensure_ascii=False,
            )
            target_tree_toks = estimate_text_tokens(tree_payload_str) if (located_target or candidates or near_misses) else 0
            tree_toks = max(int(step_ax_cache.get("tree_tokens") or 0), target_tree_toks)
            fb64, img_toks = _encode_optional_frame(post_pil or pre_img, post_rects or pre_secure_rects)

            post_sha = str(post_f_meta.get("sha256") or "")
            frame_reused = bool(post_sha and ctx.last_post_sha256 and post_sha == ctx.last_post_sha256)
            if not frame_reused or ctx.scene_revision == 0:
                ctx.scene_revision += 1
            if post_sha:
                ctx.last_post_sha256 = post_sha

            is_refused_step = bool((not eff_acted) and (status.startswith("refused_") or status == "unexpected_foreground"))
            refused_stop, refused_stop_reason = ctx.refused_tracker.record_turn(
                executed_count=1 if eff_acted else 0,
                refused_count=1 if is_refused_step else 0,
            )

            post_state_dict: dict[str, Any] = {
                "window_owner": str(post_fg.get("frontmost_owner") or ""),
                "window_title": str(post_fg.get("window_title") or ""),
                "visual_changed": bool(visual_changed),
                "goal_verified": goal_verified,
                "detail": detail,
                "scene_revision": ctx.scene_revision,
                "frame_reused": frame_reused,
            }
            if unverified_reason or goal_verified == "unverified":
                post_state_dict["unverified_reason"] = unverified_reason or detail
                post_state_dict["do_not_blind_retry"] = True
            if unexpected_foreground:
                post_state_dict["unexpected_foreground"] = True

            att_info = dict(step_ax_cache.get("attempt_info") or {})
            fb_reason = str(att_info.get("fallback_reason") or "")
            eff_res_reason = resolution_reason
            if not eff_res_reason:
                if targeting_source == "tree":
                    eff_res_reason = (
                        "resolved_uniquely_from_ax_tree"
                        if match_status == "unique"
                        else f"ax_tree_evaluated_{match_status}"
                    )
                elif targeting_source == "vision":
                    eff_res_reason = (
                        f"ax_tree_fallback({fb_reason or 'no_unique_ax_match'})->vision_grounder"
                    )
                elif isinstance(disagreement, Mapping) and disagreement.get("reason"):
                    eff_res_reason = f"precondition_refusal:{disagreement['reason']}"
                elif contradicted_goal is not None:
                    eff_res_reason = "pre_action_goal_gate_refusal"
                else:
                    eff_res_reason = f"direct_{tool_name}_without_element_lookup"
            att_info["resolution_reason"] = eff_res_reason

            is_readonly_obs = tool_name in ("check", "find")
            is_pass = bool(ok and (goal_verified == "yes" or (is_readonly_obs and goal_verified in ("yes", "no"))))

            payload: dict[str, Any] = {
                "ok": bool(ok),
                "passed": is_pass,
                "acted": eff_acted,
                "run_id": ctx.run_id,
                "step_index": step_handle.step_index,
                "status": status,
                "targeting_source": targeting_source,
                "resolution_reason": eff_res_reason,
                "match_status": match_status,
                "located_target": located_target,
                "candidates": candidates,
                "post_state": post_state_dict,
                "evidence": {
                    "run_dir": str(rec.run_dir),
                    "events_path": str(rec.events_path),
                    "pre_frame_path": pre_f_meta.get("path"),
                    "post_frame_path": post_f_meta.get("path"),
                },
            }
            if failed_phase:
                payload["failed_phase"] = failed_phase
            if unexpected_foreground:
                payload["unexpected_foreground"] = True
            if refused_stop:
                payload["refused_turn_limit"] = {
                    "stopped": True,
                    "consecutive_refused_turns": ctx.refused_tracker.consecutive_refused_turns,
                    "reason": refused_stop_reason,
                }
            if observation is not None:
                payload["observation"] = dict(observation)
            if isinstance(tab_fields, Mapping):
                for tk, tv in tab_fields.items():
                    payload[str(tk)] = tv
            if interrupted_info is not None:
                payload["interrupted"] = dict(interrupted_info)
                payload["orchestrator_directive"] = (
                    "HARD_STOP: Operator aborted this action mid-flight. Stop immediately. "
                    "Do NOT retry, do NOT queue follow-up steps, and do NOT report the action as completed."
                )
            if near_misses:
                payload["near_misses"] = near_misses
            if available_tabs:
                payload["available_tabs"] = list(available_tabs)[:12]
            if scroll_state is not None:
                payload["scroll_state"] = scroll_state
            if contradicted_goal is not None:
                payload["contradicted_goal"] = contradicted_goal
            if disagreement is not None:
                payload["disagreement"] = disagreement
            if observed_context is not None:
                payload["observed_context"] = observed_context
            if vision_error is not None:
                payload["vision_error"] = dict(vision_error)
            if step_lock_info is not None:
                payload["lock"] = dict(step_lock_info)
            if step_servo_info is not None:
                payload["servo"] = dict(step_servo_info)

            eff_next_step = next_step
            if eff_next_step is None and (status.startswith("refused_") or status == "vision_unavailable"):
                eff_next_step = _build_default_refusal_next_step(
                    status_val=status,
                    disagreement_val=disagreement,
                    contradicted_val=contradicted_goal,
                    cands_val=candidates,
                    near_misses_val=near_misses,
                    scroll_val=scroll_state,
                    available_tabs_val=available_tabs,
                )
            if eff_next_step is not None:
                payload["next_step"] = eff_next_step
                payload["recovery_directive"] = eff_next_step

            if isinstance(disagreement, Mapping):
                fg_w = disagreement.get("foreground_window") if isinstance(disagreement.get("foreground_window"), Mapping) else {}
                act_app = str(fg_w.get("owner") or pre_fg.get("frontmost_owner") or "")
                act_title = str(fg_w.get("title") or pre_fg.get("window_title") or "")
                exp_app = str(disagreement.get("expected_app") or disagreement.get("target_owner") or exp_owner or "")
                payload["actual_foreground_app"] = act_app
                payload["actual_foreground_window_title"] = act_title
                payload["expected_app"] = exp_app
                if eff_next_step is not None:
                    summary_txt = (
                        f"Focus {exp_app!r}, then retry this instruction."
                        if exp_app and disagreement.get("reason") in ("unexpected_foreground_window", "target_occluded_by_overlapping_window")
                        else str(eff_next_step.get("reason") or "Resolve foreground disagreement, then retry.")
                    )
                    payload["recommended_next_action"] = {
                        "summary": summary_txt,
                        "tool": eff_next_step.get("tool"),
                        "arguments": eff_next_step.get("arguments") or eff_next_step.get("arguments_template"),
                        "then_retry_step": eff_next_step.get("then_retry_step") or dict(step),
                    }

            struct_toks = estimate_text_tokens(json.dumps(payload, ensure_ascii=False))
            final_total_ms = round((time.monotonic() - t0) * 1000.0, 2)
            clean_phases["total_ms"] = final_total_ms
            payload["telemetry"] = {
                "tree_tokens": tree_toks,
                "tree_attempt": att_info,
                "image_tokens": img_toks,
                "structured_result_tokens": struct_toks,
                "actuator_vision_tokens_in": vision_tokens[0],
                "actuator_vision_tokens_out": vision_tokens[1],
                "actuator_verifier_tokens_in": verifier_tokens[0],
                "actuator_verifier_tokens_out": verifier_tokens[1],
                "latency_ms": round(final_total_ms, 1),
                "warm_state": step_warm_state,
                "cold_start": step_was_cold,
                "phase_timings_ms": clean_phases,
                "scene_revision": ctx.scene_revision,
                "frame_reused": frame_reused,
                "scene_graph_hit": bool(step_ax_cache.get("scene_graph_hit")),
                "action_receipt_ms": round(float(step_action_receipt_ms[0]), 2),
            }
            if status == "acted_verified" and eff_acted:
                inv = ActionRewindStack.build_inverse_step(
                    tool_name=tool_name,
                    target_label=str((located_target or {}).get("label") or eff_query or ""),
                    pre_owner=str(pre_fg.get("frontmost_owner") or ""),
                    pre_title=str(pre_fg.get("window_title") or ""),
                    verify_condition=str(verify_condition or locked_goal.success_condition or ""),
                )
                if inv is not None:
                    entry = RewindEntry(
                        step_index=step_handle.step_index,
                        tool_name=tool_name,
                        target_label=str((located_target or {}).get("label") or eff_query or ""),
                        pre_owner=str(pre_fg.get("frontmost_owner") or ""),
                        pre_title=str(pre_fg.get("window_title") or ""),
                        inverse_step=inv,
                    )
                    ctx.rewind_stack.push(entry)
                    payload["rewind_hint"] = entry.to_dict()
            if request_frame and fb64 is not None:
                payload["frame_b64"] = fb64

            from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

            step_tok_usd = estimate_provider_cost_usd(
                provider="deepseek",
                tokens_in=vision_tokens[0] + verifier_tokens[0],
                tokens_out=vision_tokens[1] + verifier_tokens[1],
            )
            with self._lock:
                self._warmed = True
                ctx.step_count += 1
                ctx.spent_usd += step_tok_usd
                ctx.last_step_mono = time.monotonic()
                if self._active_run_id == ctx.run_id:
                    self._active_run_id = None
                if self._inflight is not None and self._inflight.run_id == ctx.run_id:
                    self._inflight = None
            return payload

        # 0) Check opt-in display presence (fail closed if a shared display disconnected)
        if not is_annotation and self.displays and self._display_present is not None:
            missing_disp = [d for d in self.displays if not self._display_present(d.display_id)]
            if missing_disp:
                d0 = missing_disp[0]
                return _finalize_response(
                    ok=False,
                    status="refused_disagreement",
                    targeting_source="fallback",
                    match_status="missing",
                    located_target=None,
                    candidates=[],
                    near_misses=[],
                    scroll_state=None,
                    contradicted_goal=None,
                    disagreement={
                        "reason": "shared_display_disconnected",
                        "blocking_surface": f"Disconnected display {d0.name} [id {d0.display_id}]",
                        "foreground_window": {
                            "owner": pre_fg["frontmost_owner"],
                            "title": pre_fg["window_title"],
                        },
                        "stale_precondition": False,
                    },
                    post_fg=pre_fg,
                    visual_changed=False,
                    goal_verified="no",
                    detail=f'Opted-in display "{d0.name}" [id {d0.display_id}] disconnected; refusing action.',
                    post_raw_frame=pre_raw,
                    post_pil=pre_img,
                    post_rects=pre_secure_rects,
                    agent_behavior="stopped",
                )

        # 1) Stale Precondition Gate (>10s idle or MouseYieldMonitor human intervention)
        exp_owner = canonical_browser_name(str(step.get("expected_window_owner") or "").strip())
        if not exp_owner and tool_name == "activate_browser_tab" and tool_args.get("browser"):
            # When activate_browser_tab names a target browser while a DIFFERENT app is in the foreground,
            # enforce the explicit wrong-foreground refusal rather than silently auto-focus-and-acting across apps.
            exp_owner = canonical_browser_name(str(tool_args.get("browser") or ""))
        exp_title = str(step.get("expected_window_title") or "").strip()
        rebase_ack = bool(step.get("rebase", False))
        if has_stale_trigger and is_mutating and not rebase_ack:
            owner_mismatch = bool(
                (exp_owner and exp_owner.casefold() != pre_fg["frontmost_owner"].casefold())
                or (
                    not exp_owner
                    and ctx.last_foreground_owner
                    and pre_fg["frontmost_owner"]
                    and ctx.last_foreground_owner.casefold() != pre_fg["frontmost_owner"].casefold()
                )
            )
            title_mismatch = bool(
                (exp_title and exp_title.casefold() not in pre_fg["window_title"].casefold())
                or (
                    not exp_title
                    and ctx.last_foreground_title
                    and pre_fg["window_title"]
                    and ctx.last_foreground_title.casefold() != pre_fg["window_title"].casefold()
                )
            )
            if owner_mismatch or title_mismatch or ctx.human_intervened:
                prev_desc = f"{exp_owner or ctx.last_foreground_owner or 'previous app'} ({exp_title or ctx.last_foreground_title or 'previous window'})"
                live_desc = f"{pre_fg['frontmost_owner'] or 'unknown'} ({pre_fg['window_title'] or 'untitled'})"
                with self._lock:
                    # Rebase stored foreground snapshot once refused so the rebased follow-up call can proceed
                    ctx.last_foreground_owner = pre_fg["frontmost_owner"]
                    ctx.last_foreground_title = pre_fg["window_title"]
                    ctx.human_intervened = False
                resolver.invalidate_cache()
                return _finalize_response(
                    ok=False,
                    status="refused_disagreement",
                    targeting_source="fallback",
                    match_status="missing",
                    located_target=None,
                    candidates=[],
                    near_misses=[],
                    scroll_state=None,
                    contradicted_goal=None,
                    disagreement={
                        "reason": "stale_precondition_ui_changed",
                        "stale_precondition": True,
                        "blocking_surface": live_desc,
                        "foreground_window": {
                            "owner": pre_fg["frontmost_owner"],
                            "title": pre_fg["window_title"],
                        },
                        "remembered_window": prev_desc,
                    },
                    post_fg=pre_fg,
                    visual_changed=False,
                    goal_verified="no",
                    detail=(
                        f"Refused stale mutation: live UI is now {live_desc} (remembered {prev_desc}; "
                        f"human_intervened={observed_context['human_intervened'] if observed_context else False}, "
                        f"idle={idle_s:.1f}s). Rebase on observed_context before acting."
                    ),
                    post_raw_frame=pre_raw,
                    post_pil=pre_img,
                    post_rects=pre_secure_rects,
                    agent_behavior="stopped",
                )
            with self._lock:
                ctx.human_intervened = False

        # Also check explicit expected_window_owner / expected_window_title disagreement even with <10s idle!
        # (Note: focus_window and launch_app are intended to bring a non-frontmost app forward, so they are exempt.)
        if (
            not rebase_ack
            and is_mutating
            and tool_name not in ("focus_window", "launch_app")
            and (
                (exp_owner and pre_fg["frontmost_owner"] and exp_owner.casefold() != pre_fg["frontmost_owner"].casefold())
                or (exp_title and pre_fg["window_title"] and exp_title.casefold() not in pre_fg["window_title"].casefold())
            )
        ):
            live_desc = f"{pre_fg['frontmost_owner']} ({pre_fg['window_title']})"
            return _finalize_response(
                ok=False,
                status="refused_disagreement",
                targeting_source="fallback",
                match_status="missing",
                located_target=None,
                candidates=[],
                near_misses=[],
                scroll_state=None,
                contradicted_goal=None,
                disagreement={
                    "reason": "unexpected_foreground_window",
                    "stale_precondition": False,
                    "blocking_surface": live_desc,
                    "actual_foreground_app": pre_fg["frontmost_owner"],
                    "expected_app": exp_owner,
                    "foreground_window": {
                        "owner": pre_fg["frontmost_owner"],
                        "title": pre_fg["window_title"],
                    },
                },
                post_fg=pre_fg,
                visual_changed=False,
                goal_verified="no",
                detail=f"Expected window {exp_owner or '*'} ({exp_title or '*'}), but foreground window is {live_desc}.",
                post_raw_frame=pre_raw,
                post_pil=pre_img,
                post_rects=pre_secure_rects,
                agent_behavior="stopped",
            )

        # 2) Pre-Resolution Verb & Prohibited-Action Goal Gate (refused_goal_violation)
        gate_tool = "type_text" if tool_name == "fill" else tool_name
        gate_pre = evaluate_pre_action_goal_gate(
            locked_goal,
            tool_name=gate_tool,
            args=tool_args,
        )
        if not gate_pre.get("allowed", True):
            sig = (gate_tool, eff_query.lower() or str(tool_args.get("keys") or "").lower())
            ctx.refusal_counts[sig] = ctx.refusal_counts.get(sig, 0) + 1
            c_field = str(gate_pre.get("contradicted_field") or "verb")
            c_val = gate_pre.get("contradicted_value")
            sugg = str(gate_pre.get("suggested_correction") or "")
            expl = str(gate_pre.get("explanation") or "")
            return _finalize_response(
                ok=False,
                status="refused_goal_violation",
                targeting_source="fallback",
                match_status="missing",
                located_target=None,
                candidates=[],
                near_misses=[],
                scroll_state=None,
                contradicted_goal={
                    "field": c_field,
                    "value": c_val,
                    "contradicted_fields": list(gate_pre.get("contradicted_fields") or [c_field]),
                    "reason_code": str(gate_pre.get("reason_code") or ""),
                    "explanation": expl,
                    "suggested_correction": sugg,
                    "allowed_tools": list(gate_pre.get("allowed_tools") or ()),
                    "repeat_refusal_count": ctx.refusal_counts[sig],
                },
                disagreement=None,
                post_fg=pre_fg,
                visual_changed=False,
                goal_verified="no",
                detail=f"Goal violation on RunGoal.{c_field}={c_val!r}: {expl} Correction: {sugg}",
                post_raw_frame=pre_raw,
                post_pil=pre_img,
                post_rects=pre_secure_rects,
                agent_behavior="stopped",
                goal_gate_record=gate_pre,
            )

        # 3) Forbid blind coordinate guessing on pointer/target verbs
        if (
            raw_verb in _POINTER_TARGET_REQUIRED_VERBS or tool_name in ("annotate_screen", "find")
        ) and not eff_query:
            return _finalize_response(
                ok=False,
                status="refused_missing",
                targeting_source="fallback",
                match_status="missing",
                located_target=None,
                candidates=[],
                near_misses=[],
                scroll_state=await asyncio.to_thread(self._inspect_scroll, pre_fg["pid"]),
                contradicted_goal=None,
                disagreement=None,
                post_fg=pre_fg,
                visual_changed=False,
                goal_verified="no",
                detail=f"Refused blind {raw_verb}: provide semantic target_query or @tN ref_id (coordinate guessing is prohibited).",
                post_raw_frame=pre_raw,
                post_pil=pre_img,
                post_rects=pre_secure_rects,
                agent_behavior="stopped",
                goal_gate_record=gate_pre,
            )

        # 4) Modal / Sheet Disagreement Check before acting on occluded UI
        if pre_fg.get("modal_surface") and is_mutating:
            modal_desc = pre_fg["modal_surface"]
            # Allow only if the step explicitly addresses the modal dialog/button (e.g. Cancel, OK, Allow, Dismiss, Save)
            modal_words = set(_norm_words(modal_desc)) | {"ok", "cancel", "allow", "deny", "close", "dismiss", "save", "don", "continue"}
            q_words = set(_norm_words(eff_query))
            keys_low = str(tool_args.get("keys") or "").lower()
            targets_modal = bool((q_words and (q_words & modal_words)) or keys_low in ("escape", "esc"))
            if not targets_modal:
                return _finalize_response(
                    ok=False,
                    status="refused_disagreement",
                    targeting_source="fallback",
                    match_status="missing",
                    located_target=None,
                    candidates=[],
                    near_misses=[],
                    scroll_state=None,
                    contradicted_goal=None,
                    disagreement={
                        "reason": "modal_or_sheet_occluding_target",
                        "stale_precondition": False,
                        "blocking_surface": modal_desc,
                        "foreground_window": {
                            "owner": pre_fg["frontmost_owner"],
                            "title": pre_fg["window_title"],
                        },
                    },
                    post_fg=pre_fg,
                    visual_changed=False,
                    goal_verified="no",
                    detail=f"Target is occluded by active modal/sheet ({modal_desc}) on {pre_fg['frontmost_owner']}. Address or dismiss the blocking surface first.",
                    post_raw_frame=pre_raw,
                    post_pil=pre_img,
                    post_rects=pre_secure_rects,
                    agent_behavior="stopped",
                    goal_gate_record=gate_pre,
                )

        # 5) Register in-flight step cancellation state + standalone keyboard monitor (zero live socket required)
        action_summary = (
            f"{raw_verb} {eff_query}".strip()
            if eff_query
            else (
                f"{raw_verb} ({tool_args.get('ms')}ms)"
                if tool_name == "wait"
                else (
                    f"{raw_verb} ({tool_args.get('keys')})"
                    if tool_name == "press_keys"
                    else raw_verb
                )
            )
        )
        inflight = _InFlightStepState(
            run_id=ctx.run_id,
            action_desc=action_summary,
            loop=asyncio.get_running_loop(),
            abort_async_event=asyncio.Event(),
            abort_thread_event=threading.Event(),
            started_mono=time.monotonic(),
            phase="initializing",
        )
        with self._lock:
            self._inflight = inflight
        self._ensure_keyboard_monitor()
        if cur_ptr is not None:
            self.mouse_yield.reset(current_xy=cur_ptr)

        async def _race_abort(awaitable_obj: Any, *, phase: str, progress: str = "") -> Any:
            inflight.phase = phase
            if progress:
                inflight.progress = progress
            if inflight.aborted or inflight.abort_async_event.is_set() or ctx.interrupted_flag:
                if inspect.iscoroutine(awaitable_obj):
                    awaitable_obj.close()
                raise _ActuatorAbortedError(
                    reason=inflight.reason or "double_escape",
                    phase=inflight.phase,
                    progress=inflight.progress,
                    os_dispatched=inflight.os_dispatched,
                )
            task = asyncio.ensure_future(awaitable_obj)
            abort_waiter = asyncio.create_task(inflight.abort_async_event.wait())
            try:
                done, _pending = await asyncio.wait(
                    {task, abort_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if abort_waiter in done or inflight.aborted or ctx.interrupted_flag:
                    if not task.done():
                        task.cancel()
                        task.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
                    raise _ActuatorAbortedError(
                        reason=inflight.reason or "double_escape",
                        phase=inflight.phase,
                        progress=inflight.progress,
                        os_dispatched=inflight.os_dispatched,
                    )
                return await task
            finally:
                if not abort_waiter.done():
                    abort_waiter.cancel()

        async def _abortable_sleep(duration_s: float, *, phase: str, total_ms: Optional[int] = None) -> None:
            inflight.phase = phase
            dur = max(0.0, float(duration_s))
            if total_ms is not None:
                inflight.progress = f"0/{total_ms}ms"
            if inflight.aborted or inflight.abort_async_event.is_set() or ctx.interrupted_flag:
                if total_ms is not None:
                    elapsed_now = int(round((time.monotonic() - inflight.started_mono) * 1000.0))
                    inflight.progress = f"aborted at {min(total_ms, elapsed_now)}ms of {total_ms}ms"
                raise _ActuatorAbortedError(
                    reason=inflight.reason or "double_escape",
                    phase=phase,
                    progress=inflight.progress,
                    os_dispatched=inflight.os_dispatched,
                )
            if dur <= 0.0:
                return
            t_wait0 = time.monotonic()
            try:
                await asyncio.wait_for(inflight.abort_async_event.wait(), timeout=dur)
                if total_ms is not None:
                    waited_ms = int(round((time.monotonic() - t_wait0) * 1000.0))
                    inflight.progress = f"aborted at {min(total_ms, waited_ms)}ms of {total_ms}ms"
                raise _ActuatorAbortedError(
                    reason=inflight.reason or "double_escape",
                    phase=phase,
                    progress=inflight.progress,
                    os_dispatched=inflight.os_dispatched,
                )
            except asyncio.TimeoutError:
                if inflight.aborted or ctx.interrupted_flag:
                    raise _ActuatorAbortedError(
                        reason=inflight.reason or "double_escape",
                        phase=phase,
                        progress=inflight.progress,
                        os_dispatched=inflight.os_dispatched,
                    )
                if total_ms is not None:
                    inflight.progress = f"{total_ms}/{total_ms}ms"

        def _reset_after_abort(post_fg_state: Mapping[str, Any]) -> None:
            """Restore all transient actuator/resolver/input/safety state so the next instruction succeeds."""
            bg_inst = self._get_background_input()
            if bg_inst is not None:
                try:
                    bg_inst.bound_window = None
                except Exception:
                    pass
            if control is not None:
                try:
                    control.target = None
                except Exception:
                    pass
            resolver.invalidate_cache()
            try:
                self.mouse_yield.reset(current_xy=self._read_pointer_pos())
            except Exception:
                pass
            with self._lock:
                mon = self._kb_monitor
                if mon is not None:
                    mon.escape.reset()
                    mon._swallow_next_escape_key_up = False
                ctx.interrupted_flag = False
                ctx.human_intervened = False
                if post_fg_state.get("frontmost_owner"):
                    ctx.last_foreground_owner = str(post_fg_state["frontmost_owner"])
                if post_fg_state.get("window_title"):
                    ctx.last_foreground_title = str(post_fg_state["window_title"])
                if self._inflight is inflight:
                    self._inflight = None

        ptr_watch_task: Optional[asyncio.Task[None]] = None
        if self._pointer_pos_fn is not None:
            async def _pointer_preemption_watcher() -> None:
                while not inflight.aborted and not inflight.abort_async_event.is_set():
                    pos = self._read_pointer_pos()
                    if pos is not None:
                        self.mouse_yield.observe_pointer(pos[0], pos[1])
                    await asyncio.sleep(0.015)

            ptr_watch_task = asyncio.create_task(_pointer_preemption_watcher())

        located_dict: Optional[dict[str, Any]] = None
        found: Optional[ResolvedTarget] = None
        found_to: Optional[ResolvedTarget] = None
        targeting_source = "fallback"
        match_status = "unique"
        lease_token: Optional[str] = None
        transient_annotation_added = False

        try:
            # 5a) Semantic Target Resolution (Stage 1 AX -> Stage 2 Vision)
            needs_resolution = bool(
                eff_query
                and tool_name in ("click", "annotate_screen", "find", "scroll", "type_text", "fill", "drag")
            )
            if tool_name == "drag" and not eff_query and (
                tool_args.get("from_x") is None or tool_args.get("from_y") is None
            ):
                return _finalize_response(
                    ok=False,
                    status="refused_missing",
                    targeting_source="fallback",
                    match_status="missing",
                    located_target=None,
                    candidates=[],
                    near_misses=[],
                    scroll_state=await asyncio.to_thread(self._inspect_scroll, pre_fg["pid"]),
                    contradicted_goal=None,
                    disagreement=None,
                    post_fg=pre_fg,
                    visual_changed=False,
                    goal_verified="no",
                    detail="Refused blind drag: provide semantic target_query/ref_id (or explicit start and destination).",
                    post_raw_frame=pre_raw,
                    post_pil=pre_img,
                    post_rects=pre_secure_rects,
                    agent_behavior="stopped",
                    goal_gate_record=gate_pre,
                )

            if needs_resolution:
                pre_els, _pre_tabs = await _race_abort(
                    _ensure_step_tree(preferred_owner=exp_owner or pre_fg.get("frontmost_owner", "")),
                    phase="acquiring_ax_tree",
                )
                t_res0 = time.monotonic()
                found = await _race_abort(
                    resolver.resolve(
                        eff_query,
                        ambiguity_policy="ask",
                        preloaded_ax_elements=pre_els,
                        cached_frame=pre_img,
                    ),
                    phase="resolving_target",
                    progress=f"query={eff_query!r}",
                )
                rinfo = dict(resolver.last_resolution_info or {})
                targeting_source = str(rinfo.get("targeting_source") or "fallback")
                match_status = str(rinfo.get("match_status") or ("unique" if found is not None else "missing"))
                if resolver.last_vision_ms > 0:
                    phase_timings["vision_grounder_ms"] += float(resolver.last_vision_ms)
                else:
                    phase_timings["tree_acquisition_and_serialization_ms"] += max(0.0, (time.monotonic() - t_res0) * 1000.0)
                if rinfo.get("tree_fallback_reason"):
                    step_ax_cache["attempt_info"]["fallback_reason"] = str(rinfo["tree_fallback_reason"])

                if resolver.last_vision_error:
                    verr = dict(resolver.last_vision_error)
                    verr.setdefault("failed_phase", "vision_grounder")
                    verr.setdefault("status", "vision_unavailable")
                    return _finalize_response(
                        ok=False,
                        status="vision_unavailable",
                        targeting_source="vision",
                        match_status="missing",
                        located_target=None,
                        candidates=[],
                        near_misses=find_near_misses(pre_els, eff_query, resolver),
                        scroll_state=await asyncio.to_thread(self._inspect_scroll, pre_fg["pid"]),
                        contradicted_goal=None,
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="unverified",
                        detail=(
                            f"Vision unavailable (phase=vision_grounder): Stage 1 AX tree had no unique match for {eff_query!r} "
                            f"({rinfo.get('tree_fallback_reason') or 'no_ax_match'}), and Stage 2 vision grounder "
                            f"({verr.get('provider')}/{verr.get('model')}) returned an empty response after "
                            f"{verr.get('attempts', 3)} attempts ({verr.get('retries', 2)} bounded retries; cause={verr.get('cause')})."
                        ),
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="stopped",
                        goal_gate_record=gate_pre,
                        acted=False,
                        vision_error=verr,
                        unverified_reason="empty_vision_response_after_bounded_retry",
                        failed_phase="vision_grounder",
                    )

                if match_status == "ambiguous":
                    raw_cands = list(rinfo.get("candidates") or ())
                    formatted_cands: list[dict[str, Any]] = []
                    union_b = compute_union_bounds(self.displays)
                    if union_b and self._on_ensure_overlay is not None:
                        try:
                            self._on_ensure_overlay(union_b, self.displays)
                        except Exception:
                            pass
                    for idx_c, c in enumerate(raw_cands, start=1):
                        raw_ref = str(c.get("ref") or c.get("ref_id") or "")
                        if not raw_ref:
                            ct = ResolvedTarget(
                                x=int(c.get("x", 0)),
                                y=int(c.get("y", 0)),
                                label=str(c.get("label") or eff_query),
                                via="ax" if targeting_source == "tree" else "vision",
                                role=str(c.get("role") or ""),
                                display_id=str(c.get("display_id") or ""),
                                width=int(c.get("width") or 0),
                                height=int(c.get("height") or 0),
                                tree_path=str(c.get("tree_path") or ""),
                                match_status="unique",
                                candidate_count=1,
                                origin_via="ax" if targeting_source == "tree" else "vision",
                            )
                            raw_ref = resolver.register_ref(ct)
                        ref_norm = _normalize_ref_id(raw_ref)
                        cx, cy = int(c.get("x", 0)), int(c.get("y", 0))
                        cw, ch = int(c.get("width", 0)), int(c.get("height", 0))
                        formatted_cands.append({
                            "ref_id": ref_norm,
                            "label": str(c.get("label") or eff_query),
                            "role": str(c.get("role") or ""),
                            "tree_path": str(c.get("tree_path") or ""),
                            "bounds": _format_bounds(cx, cy, cw, ch),
                            "display_id": str(c.get("display_id") or ""),
                        })
                        try:
                            self.annotation_state.show_annotation(
                                "step",
                                cx,
                                cy,
                                label=str(c.get("label") or f"Option {idx_c}")[:36],
                                semantic_color="#f59e0b",
                                ttl_s=8.0,
                                step_num=idx_c,
                            )
                        except Exception:
                            pass

                    return _finalize_response(
                        ok=False,
                        status="refused_ambiguous",
                        targeting_source=targeting_source,
                        match_status="ambiguous",
                        located_target=None,
                        candidates=formatted_cands,
                        near_misses=[],
                        scroll_state=None,
                        contradicted_goal=None,
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="no",
                        detail=(
                            f'Ambiguous target "{eff_query}" matched {len(formatted_cands)} candidates. '
                            "Re-call with the specific ref_id from context or ask the operator ONE clarifying question."
                        ),
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="asked",
                        goal_gate_record=gate_pre,
                    )

                if found is None or match_status == "missing":
                    ax_els = step_ax_cache["elements"] if step_ax_cache["loaded"] else ()
                    n_misses = find_near_misses(ax_els, eff_query, resolver)
                    s_state = await asyncio.to_thread(self._inspect_scroll, pre_fg["pid"])
                    return _finalize_response(
                        ok=False,
                        status="refused_missing",
                        targeting_source=targeting_source,
                        match_status="missing",
                        located_target=None,
                        candidates=[],
                        near_misses=n_misses,
                        scroll_state=s_state,
                        contradicted_goal=None,
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="no",
                        detail=(
                            f'Target "{eff_query}" not found in AX tree or vision grounding; '
                            f"refused without coordinate guessing ({len(n_misses)} near_misses)."
                        ),
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="stopped",
                        goal_gate_record=gate_pre,
                    )

                # --- Lock-On (Phase 1): verify the resolved click point against the real AX
                # element under it (sub-ms, $0) and micro-probe inside the target's own bounds
                # if the centre misses, instead of clicking blindly and readjusting later.
                if found is not None and tool_name in (
                    "click",
                    "double_click",
                    "right_click",
                    "drag",
                    "scroll",
                    "type_text",
                    "fill",
                    "annotate_screen",
                ):
                    try:
                        l_info, (lx, ly) = lock_resolved_target(found, hit_test=self._hit_test_fn)
                        step_lock_info = l_info
                        if l_info.get("status") == "matched" and (lx, ly) != (int(found.x), int(found.y)):
                            found = replace(found, x=int(lx), y=int(ly))
                    except Exception as lock_exc:
                        logger.debug("Lock-On hit-test skipped: %s", lock_exc)

                # --- Lock-On (Pillar C): visual-servo fallback for no-AX surfaces ---
                # When the hit-test cannot verify the point (no accessibility element under the
                # target — canvas / games / custom-drawn UIs), re-capture a fresh frame, find the
                # target patch near the resolved point and correct the point locally
                # (observe -> measure error -> move). Zero cloud tokens.
                if (
                    found is not None
                    and step_lock_info is not None
                    and step_lock_info.get("status") == "unverified"
                    and tool_name in ("click", "double_click", "right_click", "scroll", "drag")
                    and pre_img is not None
                    and cap_fn is not None
                ):
                    try:
                        servo_raw = await _race_abort(asyncio.to_thread(cap_fn), phase="servo_capture")
                        servo_img, _servo_rects = self._decode_pil(servo_raw)
                        if servo_img is not None:
                            union_b_servo = compute_union_bounds(self.displays)
                            if union_b_servo:
                                sres = await asyncio.to_thread(
                                    visual_servo_point,
                                    pre_img,
                                    servo_img,
                                    bounds=union_b_servo,
                                    point=(int(found.x), int(found.y)),
                                )
                                step_servo_info = sres.to_dict()
                                step_servo_info["label"] = str(found.label or "")
                                step_servo_info["original_x"] = int(found.x)
                                step_servo_info["original_y"] = int(found.y)
                                if sres.reason in ("ok", "shifted") and (int(sres.x), int(sres.y)) != (int(found.x), int(found.y)):
                                    found = replace(found, x=int(sres.x), y=int(sres.y))
                    except _ActuatorAbortedError:
                        raise
                    except Exception as servo_exc:
                        logger.debug("visual servo skipped: %s", servo_exc)

                assigned_ref = (
                    _normalize_ref_id(step.get("ref_id"))
                    if step.get("ref_id")
                    else f"@{resolver.register_ref(found)}"
                )
                located_dict = {
                    "ref_id": assigned_ref,
                    "label": str(found.label or eff_query),
                    "role": str(found.role or ""),
                    "tree_path": str(found.tree_path or ""),
                    "bounds": _format_bounds(found.x, found.y, found.width, found.height),
                    "display_id": str(found.display_id or ""),
                }

                # Post-resolution Goal Gate check (catches e.g. clicking an AXTab/AXLink during a field-edit goal!)
                gate_post_res = evaluate_pre_action_goal_gate(
                    locked_goal,
                    tool_name=gate_tool,
                    args=tool_args,
                    resolved_target_name=located_dict["label"],
                    resolved_target_role=located_dict["role"],
                )
                gate_pre = gate_post_res
                if not gate_post_res.get("allowed", True):
                    c_field = str(gate_post_res.get("contradicted_field") or "verb")
                    c_val = gate_post_res.get("contradicted_value")
                    sugg = str(gate_post_res.get("suggested_correction") or "")
                    expl = str(gate_post_res.get("explanation") or "")
                    return _finalize_response(
                        ok=False,
                        status="refused_goal_violation",
                        targeting_source=targeting_source,
                        match_status="unique",
                        located_target=located_dict,
                        candidates=[],
                        near_misses=[],
                        scroll_state=None,
                        contradicted_goal={
                            "field": c_field,
                            "value": c_val,
                            "contradicted_fields": list(gate_post_res.get("contradicted_fields") or [c_field]),
                            "reason_code": str(gate_post_res.get("reason_code") or ""),
                            "explanation": expl,
                            "suggested_correction": sugg,
                            "allowed_tools": list(gate_post_res.get("allowed_tools") or ()),
                        },
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="no",
                        detail=f"Goal violation on RunGoal.{c_field}={c_val!r}: {expl} Correction: {sugg}",
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="stopped",
                        goal_gate_record=gate_post_res,
                    )

                # Point-level window occlusion check: does an unexpected overlapping window cover (found.x, found.y)?
                bg_probe = self._get_background_input()
                expected_target_owner = (
                    found.tree_path.split(" > ", 1)[0].strip()
                    if (" > " in (found.tree_path or ""))
                    else ""
                )
                if (
                    is_mutating
                    and bg_probe is not None
                    and hasattr(bg_probe, "window_at")
                    and expected_target_owner
                    and expected_target_owner != "App"
                    and not expected_target_owner.startswith("vision[")
                ):
                    hit_win = await _race_abort(
                        asyncio.to_thread(bg_probe.window_at, found.x, found.y),
                        phase="checking_occlusion",
                    )
                    if hit_win is not None and control is not None:
                        try:
                            win_owners = dict(await asyncio.to_thread(lambda: list(control.windows())))
                        except AttributeError:
                            win_owners = {}
                        top_owner = win_owners.get(hit_win[:2], "")
                        if top_owner and top_owner.casefold() != expected_target_owner.casefold():
                            return _finalize_response(
                                ok=False,
                                status="refused_disagreement",
                                targeting_source=targeting_source,
                                match_status="unique",
                                located_target=located_dict,
                                candidates=[],
                                near_misses=[],
                                scroll_state=None,
                                contradicted_goal=None,
                                disagreement={
                                    "reason": "target_occluded_by_overlapping_window",
                                    "stale_precondition": False,
                                    "blocking_surface": f"{top_owner} window covering ({found.x}, {found.y})",
                                    "foreground_window": {
                                        "owner": top_owner,
                                        "title": pre_fg["window_title"] if top_owner == pre_fg["frontmost_owner"] else "",
                                    },
                                    "target_owner": expected_target_owner,
                                },
                                post_fg=pre_fg,
                                visual_changed=False,
                                goal_verified="no",
                                detail=(
                                    f"Target {located_dict['label']!r} ({expected_target_owner}) is occluded at "
                                    f"({found.x}, {found.y}) by {top_owner}."
                                ),
                                post_raw_frame=pre_raw,
                                post_pil=pre_img,
                                post_rects=pre_secure_rects,
                                agent_behavior="stopped",
                                goal_gate_record=gate_pre,
                            )

            if tool_name == "drag":
                to_q = str(tool_args.get("to_target") or "").strip()
                if to_q:
                    pre_els_to, _ = await _race_abort(
                        _ensure_step_tree(preferred_owner=exp_owner or pre_fg.get("frontmost_owner", "")),
                        phase="acquiring_ax_tree",
                    )
                    t_dto0 = time.monotonic()
                    found_to = await _race_abort(
                        resolver.resolve(
                            to_q,
                            ambiguity_policy="ask",
                            preloaded_ax_elements=pre_els_to,
                            cached_frame=pre_img,
                        ),
                        phase="resolving_drag_destination",
                        progress=f"to_target={to_q!r}",
                    )
                    if resolver.last_vision_ms > 0:
                        phase_timings["vision_grounder_ms"] += float(resolver.last_vision_ms)
                    else:
                        phase_timings["tree_acquisition_and_serialization_ms"] += max(0.0, (time.monotonic() - t_dto0) * 1000.0)
                    rinfo_to = dict(resolver.last_resolution_info or {})
                    if str(rinfo_to.get("match_status") or "") == "ambiguous":
                        return _finalize_response(
                            ok=False,
                            status="refused_ambiguous",
                            targeting_source=str(rinfo_to.get("targeting_source") or targeting_source),
                            match_status="ambiguous",
                            located_target=located_dict,
                            candidates=[],
                            near_misses=[],
                            scroll_state=None,
                            contradicted_goal=None,
                            disagreement=None,
                            post_fg=pre_fg,
                            visual_changed=False,
                            goal_verified="no",
                            detail=f'Ambiguous drag destination "{to_q}". Specify to_ref_id or disambiguate.',
                            post_raw_frame=pre_raw,
                            post_pil=pre_img,
                            post_rects=pre_secure_rects,
                            agent_behavior="asked",
                            goal_gate_record=gate_pre,
                        )
                    if found_to is None:
                        return _finalize_response(
                            ok=False,
                            status="refused_missing",
                            targeting_source=str(rinfo_to.get("targeting_source") or targeting_source),
                            match_status="missing",
                            located_target=located_dict,
                            candidates=[],
                            near_misses=[],
                            scroll_state=await asyncio.to_thread(self._inspect_scroll, pre_fg["pid"]),
                            contradicted_goal=None,
                            disagreement=None,
                            post_fg=pre_fg,
                            visual_changed=False,
                            goal_verified="no",
                            detail=f'Drag destination "{to_q}" not found; refused without coordinate guessing.',
                            post_raw_frame=pre_raw,
                            post_pil=pre_img,
                            post_rects=pre_secure_rects,
                            agent_behavior="stopped",
                            goal_gate_record=gate_pre,
                        )
                elif tool_args.get("to_x") is None or tool_args.get("to_y") is None:
                    return _finalize_response(
                        ok=False,
                        status="refused_missing",
                        targeting_source=targeting_source,
                        match_status="missing",
                        located_target=located_dict,
                        candidates=[],
                        near_misses=[],
                        scroll_state=None,
                        contradicted_goal=None,
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="no",
                        detail="Drag requires a semantic destination (to_target_query/to_ref_id) or explicit (to_x, to_y).",
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="stopped",
                        goal_gate_record=gate_pre,
                    )

            # 6) SafetyGate check on mutating OS commands before execution (AC 8: blocked actions return refused_goal_violation cleanly)
            if is_mutating and self._safety_gate is not None:
                t_sg0 = time.monotonic()
                gate_cmd_args = dict(tool_args)
                if found is not None:
                    gate_cmd_args.setdefault("x", found.x)
                    gate_cmd_args.setdefault("y", found.y)
                if tool_name in ("navigate", "activate_browser_tab"):
                    if tool_name == "navigate" and gate_cmd_args.get("url"):
                        cmd = _tool_call_to_command("type_text", {"text": str(gate_cmd_args["url"])})
                    else:
                        cmd = _tool_call_to_command("select_browser_tab", gate_cmd_args)
                else:
                    cmd = _tool_call_to_command("type_text" if tool_name == "fill" else tool_name, gate_cmd_args)
                verdict = await _race_abort(
                    self._safety_gate.evaluate(cmd),
                    phase="evaluating_safety_gate",
                )
                phase_timings["safety_gate_ms"] += (time.monotonic() - t_sg0) * 1000.0
                if verdict.decision == "deny":
                    return _finalize_response(
                        ok=False,
                        status="refused_goal_violation",
                        targeting_source=targeting_source,
                        match_status=match_status,
                        located_target=located_dict,
                        candidates=[],
                        near_misses=[],
                        scroll_state=None,
                        contradicted_goal={
                            "field": "prohibited_actions",
                            "value": verdict.reason,
                            "contradicted_fields": ["prohibited_actions"],
                            "reason_code": f"safety_gate_deny:{verdict.reason}",
                            "explanation": f"SafetyGate denied {tool_name}: {verdict.reason}",
                            "suggested_correction": "Choose a non-destructive action or ask the operator directly.",
                            "allowed_tools": [],
                        },
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="no",
                        detail=f"SafetyGate denied {tool_name}: {verdict.reason}",
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="stopped",
                        goal_gate_record=gate_pre,
                    )
                if verdict.decision == "confirm":
                    approved = False
                    if self._confirm_action is not None:
                        res_c = self._confirm_action(tool_name, gate_cmd_args, verdict)
                        approved = bool(
                            await _race_abort(res_c, phase="awaiting_confirmation")
                            if inspect.isawaitable(res_c)
                            else res_c
                        )
                    if not approved:
                        return _finalize_response(
                            ok=False,
                            status="refused_goal_violation",
                            targeting_source=targeting_source,
                            match_status=match_status,
                            located_target=located_dict,
                            candidates=[],
                            near_misses=[],
                            scroll_state=None,
                            contradicted_goal={
                                "field": "prohibited_actions",
                                "value": verdict.reason,
                                "contradicted_fields": ["prohibited_actions"],
                                "reason_code": f"safety_gate_confirm_denied:{verdict.reason}",
                                "explanation": f"Operator confirmation required and not granted for {tool_name} ({verdict.reason}).",
                                "suggested_correction": "Ask the operator before performing destructive/close shortcuts.",
                                "allowed_tools": [],
                            },
                            disagreement=None,
                            post_fg=pre_fg,
                            visual_changed=False,
                            goal_verified="no",
                            detail=f"Confirmation denied for {tool_name} ({verdict.reason}).",
                            post_raw_frame=pre_raw,
                            post_pil=pre_img,
                            post_rects=pre_secure_rects,
                            agent_behavior="asked",
                            goal_gate_record=gate_pre,
                        )

            # 7) Execute the single atomic action under desktop_acting_lease
            if is_mutating:
                try:
                    holder = desktop_acting_lease.acquire("base-jump-actuator", task_label=f"act:{tool_name}")
                    lease_token = holder.token
                except ActingLeaseError as exc:
                    return _finalize_response(
                        ok=False,
                        status="interrupted_by_user",
                        targeting_source=targeting_source,
                        match_status=match_status,
                        located_target=located_dict,
                        candidates=[],
                        near_misses=[],
                        scroll_state=None,
                        contradicted_goal=None,
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="no",
                        detail=f"Desktop acting lease unavailable: {exc}",
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="stopped",
                        goal_gate_record=gate_pre,
                        acted=False,
                        interrupted_info={
                            "what_was_interrupted": inflight.action_desc,
                            "verb": raw_verb,
                            "tool_name": tool_name,
                            "target": str((located_dict or {}).get("label") or eff_query or ""),
                            "phase": "acquiring_acting_lease",
                            "progress": "blocked_before_dispatch",
                            "elapsed_ms": round((time.monotonic() - inflight.started_mono) * 1000.0, 1),
                            "os_input_dispatched_before_abort": False,
                            "trigger": "acting_lease_preempted",
                            "user_intervened": True,
                            "hard_stop": True,
                        },
                    )

            pre_sig = (
                await asyncio.to_thread(WindowControl.signature_from_image, pre_img)
                if pre_img is not None
                else None
            )
            ax_fn_snap = self._ax_collector or collect_macos_ax_elements
            target_ax_owner = (
                (found.tree_path.split(" > ", 1)[0].strip() if (found and " > " in (found.tree_path or "")) else "")
                or pre_fg.get("frontmost_owner")
                or ""
            )
            pre_ax_pairs: set[tuple[str, str]] = set()
            if is_mutating and not is_annotation and tool_name not in ("select_browser_tab", "focus_window"):
                try:
                    raw_pre_ax, _ = await _ensure_step_tree(preferred_owner=target_ax_owner)
                    pre_ax_pairs = {
                        (e.role, e.label.strip())
                        for e in raw_pre_ax
                        if e.label and e.label.strip() and (not target_ax_owner or not e.owner or e.owner.casefold() == target_ax_owner.casefold())
                    }
                except Exception:
                    pre_ax_pairs = set()

            win_before_sig: Optional[bytes] = None
            step_tab_fields: Optional[dict[str, Any]] = None
            action_ok = False
            text_verified = False
            overlay_changed = False
            skip_post_ax_crawl = False
            exec_error = ""

            t_disp0 = time.monotonic()
            union_b = compute_union_bounds(self.displays)
            if union_b and self._on_ensure_overlay is not None and (is_annotation or found is not None):
                try:
                    self._on_ensure_overlay(union_b, self.displays)
                except Exception:
                    pass

            if tool_name == "find":
                await _abortable_sleep(0.0, phase="executing_find")
                action_ok = found is not None
                phase_timings["dispatch_ms"] += (time.monotonic() - t_disp0) * 1000.0
                obs_find = {
                    "kind": "find",
                    "source": targeting_source,
                    "found": action_ok,
                    "located_target": located_dict,
                    "frontmost_app": str(pre_fg.get("frontmost_owner") or ""),
                    "window_title": str(pre_fg.get("window_title") or ""),
                }
                return _finalize_response(
                    ok=action_ok,
                    status="acted_verified" if action_ok else "refused_missing",
                    targeting_source=targeting_source,
                    match_status=match_status,
                    located_target=located_dict,
                    candidates=[],
                    near_misses=[],
                    scroll_state=None,
                    contradicted_goal=None,
                    disagreement=None,
                    post_fg=pre_fg,
                    visual_changed=False,
                    goal_verified="yes" if action_ok else "no",
                    detail=f"Located {located_dict['label']!r} via {targeting_source}." if (action_ok and located_dict) else "Target not found.",
                    post_raw_frame=pre_raw,
                    post_pil=pre_img,
                    post_rects=pre_secure_rects,
                    agent_behavior="acted" if action_ok else "stopped",
                    goal_gate_record=gate_pre,
                    acted=False,
                    observation=obs_find,
                )
            elif tool_name == "check":
                q_str = str(tool_args.get("question") or "")
                chk_els, chk_tabs = await _race_abort(
                    _ensure_step_tree(preferred_owner=exp_owner or pre_fg.get("frontmost_owner", "")),
                    phase="checking_ax_tree",
                )
                tree_answer = self._try_tree_first_check(
                    q_str,
                    pre_fg=pre_fg,
                    ax_elements=chk_els,
                    browser_tabs=chk_tabs,
                )
                if tree_answer is not None:
                    ans_t, det_t = tree_answer
                    obs_tree = {
                        "kind": "check",
                        "question": q_str,
                        "answer": ans_t,
                        "detail": det_t,
                        "source": "tree",
                        "verifier_invoked": False,
                        "frontmost_app": str(pre_fg.get("frontmost_owner") or ""),
                        "window_title": str(pre_fg.get("window_title") or ""),
                    }
                    return _finalize_response(
                        ok=True,
                        status="acted_verified" if ans_t == "yes" else "acted_unverified",
                        targeting_source="tree",
                        match_status="unique",
                        located_target=None,
                        candidates=[],
                        near_misses=[],
                        scroll_state=None,
                        contradicted_goal=None,
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified=ans_t,
                        detail=det_t,
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="acted",
                        goal_gate_record=gate_pre,
                        acted=False,
                        resolution_reason="resolved_readonly_observation_from_ax_tree",
                        observation=obs_tree,
                    )

                # Tree could not answer -> fall back to single-call Vision observation on cached pre_img (no second frame capture, no post verifier!)
                step_ax_cache["attempt_info"]["fallback_reason"] = "question_requires_visual_grounding"
                t_vc0 = time.monotonic()
                chk_res = await _race_abort(
                    resolver.check(q_str, frame=pre_img),
                    phase="checking_screen_vision",
                )
                phase_timings["vision_grounder_ms"] += (time.monotonic() - t_vc0) * 1000.0
                if chk_res.get("vision_empty"):
                    verr = dict(chk_res.get("vision_error") or {})
                    f_phase = str(chk_res.get("failed_phase") or verr.get("failed_phase") or "vision_observation")
                    verr["failed_phase"] = f_phase
                    verr["status"] = "vision_unavailable"
                    return _finalize_response(
                        ok=False,
                        status="vision_unavailable",
                        targeting_source="vision",
                        match_status="missing",
                        located_target=None,
                        candidates=[],
                        near_misses=[],
                        scroll_state=None,
                        contradicted_goal=None,
                        disagreement=None,
                        post_fg=pre_fg,
                        visual_changed=False,
                        goal_verified="unverified",
                        detail=(
                            f"Vision unavailable (phase={f_phase}): {chk_res.get('detail') or 'Vision model returned empty output after bounded retries.'}"
                        ),
                        post_raw_frame=pre_raw,
                        post_pil=pre_img,
                        post_rects=pre_secure_rects,
                        agent_behavior="stopped",
                        goal_gate_record=gate_pre,
                        acted=False,
                        vision_error=verr,
                        unverified_reason="empty_vision_response_after_bounded_retry",
                        failed_phase=f_phase,
                    )
                ans_c = str(chk_res.get("answer") or "unverified").strip().lower()
                if ans_c == "unclear" or ans_c not in ("yes", "no", "unverified"):
                    ans_c = "unverified"
                action_ok = bool(chk_res.get("ok")) and ans_c != "unverified"
                det_c = str(chk_res.get("detail") or "").strip()
                unv_reason = str(chk_res.get("unverified_reason") or (det_c if ans_c == "unverified" else ""))
                st_check = (
                    "acted_verified"
                    if ans_c == "yes"
                    else ("acted_unverified" if ans_c == "no" else "unverified")
                )
                obs_vis = {
                    "kind": "check",
                    "question": q_str,
                    "answer": ans_c,
                    "detail": det_c or f"Screen check returned {ans_c}.",
                    "source": "vision",
                    "verifier_invoked": False,
                    "frontmost_app": str(pre_fg.get("frontmost_owner") or ""),
                    "window_title": str(pre_fg.get("window_title") or ""),
                }
                return _finalize_response(
                    ok=action_ok,
                    status=st_check,
                    targeting_source="vision",
                    match_status="unique",
                    located_target=None,
                    candidates=[],
                    near_misses=[],
                    scroll_state=None,
                    contradicted_goal=None,
                    disagreement=None,
                    post_fg=pre_fg,
                    visual_changed=False,
                    goal_verified=ans_c,
                    detail=det_c or f"Screen check returned {ans_c}.",
                    post_raw_frame=pre_raw,
                    post_pil=pre_img,
                    post_rects=pre_secure_rects,
                    agent_behavior="acted" if action_ok else "stopped",
                    goal_gate_record=gate_pre,
                    acted=False,
                    unverified_reason=unv_reason,
                    observation=obs_vis,
                )
            elif tool_name == "clear_annotations":
                await _abortable_sleep(0.0, phase="clearing_annotations")
                self.annotation_state.clear(clear_backdrop=False)
                action_ok = True
                overlay_changed = True
            elif tool_name == "annotate_screen" and found is not None:
                await _abortable_sleep(0.0, phase="annotating_screen")
                glide_ann = self.annotation_state.agent_cursor.glide_to(found.x, found.y)
                if glide_ann > 0:
                    await _abortable_sleep(min(0.18, glide_ann), phase="annotating_cursor_glide")
                kind = str(tool_args.get("kind") or "arrow").strip().lower()
                label = str(tool_args.get("text") or found.label or "")
                t_disp = _display_containing_point(self.displays, found.x, found.y)
                if kind == "arrow":
                    go_left = t_disp is None or (found.x - int(t_disp.x)) >= 170
                    go_up = t_disp is None or (found.y - int(t_disp.y)) >= 110
                    tx = found.x - 135 if go_left else found.x + 135
                    ty = found.y - 75 if go_up else found.y + 75
                    self.annotation_state.show_annotation("arrow", tx, ty, x2=found.x, y2=found.y, label=label, ttl_s=10.0)
                elif kind in ("box", "highlight"):
                    bw = max(44, int(found.width) + 14) if int(found.width) > 0 else 180
                    bh = max(32, int(found.height) + 12) if int(found.height) > 0 else 80
                    self.annotation_state.show_annotation(kind, found.x - bw // 2, found.y - bh // 2, w=bw, h=bh, label=label, ttl_s=10.0)
                elif kind == "circle":
                    diam = max(56, max(int(found.width), int(found.height)) + 18) if (found.width or found.height) else 68
                    self.annotation_state.show_annotation("circle", found.x, found.y, w=diam, h=diam, label=label, ttl_s=10.0)
                else:
                    self.annotation_state.show_annotation(
                        kind, found.x, found.y, label=label, ttl_s=10.0, step_num=int(tool_args.get("step") or 1)
                    )
                transient_annotation_added = True
                if tool_name in ("click", "double_click", "right_click", "type_text", "fill", "press_keys", "scroll", "drag", "activate_browser_tab", "select_browser_tab", "navigate", "focus_window"):
                    # Invalidate LiveSceneGraph & speculative cache right before mutating OS input
                    self._scene_graph.invalidate(f"pre_dispatch:{tool_name}")
                    self._speculative_cache.clear()

                if self._tool_executor is not None:
                    ex_r = self._tool_executor(tool_name, {**tool_args, "x": found.x, "y": found.y})
                    if inspect.isawaitable(ex_r):
                        await _race_abort(ex_r, phase="executing_annotate_screen")
                action_ok = True
                overlay_changed = True
            elif tool_name == "wait":
                wait_ms = max(10, int(tool_args.get("ms") or 200))
                await _abortable_sleep(float(wait_ms) / 1000.0, phase="executing_wait", total_ms=wait_ms)
                action_ok = True
            else:
                # Pointer / keyboard / drag / navigate / tab / window mutation
                bg = self._get_background_input()

                def _confine_point(pt_x: int, pt_y: int) -> tuple[int, int, str]:
                    d_hit = _display_containing_point(self.displays, pt_x, pt_y)
                    if d_hit is None:
                        raise PointerConfinementError(f"Point ({pt_x}, {pt_y}) lies outside shared displays.")
                    m_pt = map_action_to_opted_in_displays(
                        "click",
                        {
                            "display_id": str(d_hit.display_id),
                            "norm_x": (pt_x - int(d_hit.x)) / float(max(1, int(d_hit.width))),
                            "norm_y": (pt_y - int(d_hit.y)) / float(max(1, int(d_hit.height))),
                        },
                        self.displays,
                    )
                    return int(m_pt.get("x", pt_x)), int(m_pt.get("y", pt_y)), str(d_hit.display_id)

                exec_args = dict(tool_args)
                drag_from_xy: Optional[tuple[int, int]] = None
                drag_to_xy: Optional[tuple[int, int]] = None

                if tool_name == "drag":
                    raw_fx = found.x if found is not None else int(tool_args["from_x"])
                    raw_fy = found.y if found is not None else int(tool_args["from_y"])
                    raw_tx = found_to.x if found_to is not None else int(tool_args["to_x"])
                    raw_ty = found_to.y if found_to is not None else int(tool_args["to_y"])
                    fx_pt, fy_pt, f_did = _confine_point(raw_fx, raw_fy)
                    tx_pt, ty_pt, t_did = _confine_point(raw_tx, raw_ty)
                    drag_from_xy = (fx_pt, fy_pt)
                    drag_to_xy = (tx_pt, ty_pt)
                    px, py = fx_pt, fy_pt
                    mapped = {
                        **exec_args,
                        "from_x": fx_pt,
                        "from_y": fy_pt,
                        "to_x": tx_pt,
                        "to_y": ty_pt,
                        "display_id": f_did,
                        "to_display_id": t_did,
                    }
                    glide_s = self.annotation_state.agent_cursor.glide_to(fx_pt, fy_pt)
                    if glide_s > 0:
                        await _abortable_sleep(min(0.18, glide_s), phase="cursor_glide")
                elif found is not None:
                    px, py, hit_did = _confine_point(found.x, found.y)
                    exec_args["display_id"] = hit_did
                    disp = _display_containing_point(self.displays, found.x, found.y)
                    assert disp is not None
                    exec_args["norm_x"] = (found.x - int(disp.x)) / float(max(1, int(disp.width)))
                    exec_args["norm_y"] = (found.y - int(disp.y)) / float(max(1, int(disp.height)))
                    mapped = map_action_to_opted_in_displays(
                        "click" if tool_name in ("type_text", "fill") else tool_name,
                        exec_args,
                        self.displays,
                    )
                    px, py = int(mapped.get("x", px)), int(mapped.get("y", py))
                    glide_s = self.annotation_state.agent_cursor.glide_to(px, py)
                    if glide_s > 0:
                        await _abortable_sleep(min(0.18, glide_s), phase="cursor_glide")
                else:
                    mapped = dict(exec_args)
                    px, py = (None, None)

                # Re-check physical user preemption right before OS input dispatch
                if inflight.aborted or inflight.abort_async_event.is_set() or ctx.interrupted_flag:
                    raise _ActuatorAbortedError(
                        reason=inflight.reason or "double_escape",
                        phase=inflight.phase,
                        progress=inflight.progress,
                        os_dispatched=inflight.os_dispatched,
                    )

                # Finding 2: Enforce foreground guard at dispatch time for EVERY targeting source
                # (tree, ane_ocr, vision, fallback), so a slow vision call cannot click into a
                # different app that became frontmost mid-step.
                if tool_name in ("click", "double_click", "right_click", "type_text", "fill", "press_keys", "scroll", "drag"):
                    dispatch_fg = await asyncio.to_thread(self._inspect_foreground)
                    exp_owner = str(pre_fg.get("frontmost_owner") or "").strip()
                    got_owner = str(dispatch_fg.get("frontmost_owner") or "").strip()
                    if exp_owner and got_owner and exp_owner.casefold() != got_owner.casefold():
                        got_title = str(dispatch_fg.get("window_title") or "").strip()
                        fg_detail = (
                            f"Unexpected foreground window at {tool_name} dispatch "
                            f"(targeting_source={targeting_source}): expected {exp_owner!r}, "
                            f"got {got_owner!r}" + (f" ({got_title})" if got_title else "") + "; refused dispatch."
                        )
                        return _finalize_response(
                            ok=False,
                            status="unexpected_foreground",
                            targeting_source=targeting_source if needs_resolution else "fallback",
                            match_status=match_status if needs_resolution else "unique",
                            located_target=located_dict,
                            candidates=[],
                            near_misses=[],
                            scroll_state=None,
                            contradicted_goal=None,
                            disagreement={
                                "reason": "unexpected_foreground_at_dispatch",
                                "expected_owner": exp_owner,
                                "actual_owner": got_owner,
                                "actual_title": got_title,
                                "targeting_source": targeting_source,
                            },
                            post_fg=dispatch_fg,
                            visual_changed=False,
                            goal_verified="no",
                            detail=fg_detail,
                            post_raw_frame=pre_raw,
                            post_pil=pre_img,
                            post_rects=pre_secure_rects,
                            agent_behavior="stopped",
                            goal_gate_record=gate_pre,
                            acted=False,
                            unexpected_foreground=True,
                        )

                if tool_name in ("click", "double_click", "right_click", "type_text", "fill", "press_keys", "scroll", "drag", "activate_browser_tab", "select_browser_tab", "navigate", "focus_window"):
                    # Invalidate LiveSceneGraph & speculative cache right before mutating OS input
                    self._scene_graph.invalidate(f"pre_dispatch:{tool_name}")
                    self._speculative_cache.clear()

                if self._tool_executor is not None:
                    if tool_name == "fill":
                        inflight.os_dispatched = True
                        r_click = self._tool_executor("click", {**mapped, "action": "click"})
                        if inspect.isawaitable(r_click):
                            r_click = await _race_abort(r_click, phase="executing_fill_focus_click")
                        self._mark_agent_keyboard_busy(0.45)
                        r_type = self._tool_executor("type_text", {"text": str(tool_args.get("text") or "")})
                        if inspect.isawaitable(r_type):
                            r_type = await _race_abort(r_type, phase="executing_fill_type")
                        res_exec = r_type if isinstance(r_type, Mapping) else {"ok": True}
                        if tool_args.get("keys"):
                            self._mark_agent_keyboard_busy(0.35)
                            r_key = self._tool_executor("press_keys", {"keys": str(tool_args["keys"])})
                            if inspect.isawaitable(r_key):
                                await _race_abort(r_key, phase="executing_fill_key")
                    else:
                        if tool_name in ("type_text", "press_keys"):
                            self._mark_agent_keyboard_busy(0.45)
                        inflight.os_dispatched = True
                        res_exec = self._tool_executor(tool_name, mapped)
                        if inspect.isawaitable(res_exec):
                            res_exec = await _race_abort(res_exec, phase=f"executing_{tool_name}")
                    if isinstance(res_exec, Mapping) and res_exec.get("interrupted"):
                        raise _ActuatorAbortedError(
                            reason=inflight.reason or "double_escape",
                            phase=f"executing_{tool_name}",
                            progress=str(res_exec.get("progress") or inflight.progress),
                            os_dispatched=True,
                        )
                    action_ok = bool(isinstance(res_exec, Mapping) and res_exec.get("ok", False))
                    text_verified = bool(isinstance(res_exec, Mapping) and res_exec.get("text_verified", False))
                    exec_error = str(res_exec.get("error") or "") if isinstance(res_exec, Mapping) else ""
                elif bg is not None and bg.available():
                    if control is not None and px is not None and py is not None:
                        try:
                            await _race_abort(
                                asyncio.to_thread(control.bind_point, (px, py)),
                                phase="binding_target_window",
                            )
                            bg.bound_window = control.target
                            win_before_sig = await _race_abort(
                                asyncio.to_thread(control.signature),
                                phase="sampling_pre_signature",
                            )
                        except _ActuatorAbortedError:
                            raise
                        except AttributeError:
                            win_before_sig = None

                    if tool_name == "drag" and drag_from_xy is not None and drag_to_xy is not None:
                        dur_ms = max(40, int(tool_args.get("duration_ms") or 350))
                        drag_steps = max(8, min(80, dur_ms // 25))
                        inflight.phase = "executing_drag"
                        inflight.progress = f"0/{drag_steps} drag steps"
                        inflight.os_dispatched = True

                        def _on_drag_progress(step_i: int, total_i: int, cx_f: float, cy_f: float) -> None:
                            inflight.progress = (
                                f"drag step {step_i}/{total_i} at ({int(round(cx_f))}, {int(round(cy_f))})"
                            )
                            try:
                                self.annotation_state.agent_cursor.glide_to(int(round(cx_f)), int(round(cy_f)))
                            except Exception:
                                pass

                        drag_thread_fut = asyncio.to_thread(
                            bg.drag,
                            drag_from_xy[0],
                            drag_from_xy[1],
                            drag_to_xy[0],
                            drag_to_xy[1],
                            steps=drag_steps,
                            duration_s=float(dur_ms) / 1000.0,
                            abort_event=inflight.abort_thread_event,
                            on_progress=_on_drag_progress,
                        )
                        # Note: bg.drag wakes immediately on abort_thread_event and posts LeftMouseUp cleanly.
                        r_drag = await drag_thread_fut
                        if (r_drag and r_drag.get("interrupted")) or inflight.aborted:
                            c_steps = (r_drag or {}).get("completed_steps", 0)
                            t_steps = (r_drag or {}).get("total_steps", drag_steps)
                            s_at = (r_drag or {}).get("stopped_at")
                            prog_str = (
                                f"drag step {c_steps}/{t_steps}"
                                + (f" stopped at {s_at}" if s_at else "")
                            )
                            raise _ActuatorAbortedError(
                                reason=inflight.reason or "double_escape",
                                phase="executing_drag",
                                progress=prog_str,
                                os_dispatched=True,
                            )
                        action_ok = bool(r_drag and r_drag.get("ok"))
                        exec_error = str((r_drag or {}).get("error") or "")
                        if action_ok:
                            self.annotation_state.agent_cursor.glide_to(drag_to_xy[0], drag_to_xy[1])
                    elif tool_name in ("activate_browser_tab", "select_browser_tab", "navigate"):
                        url_to_open = str(tool_args.get("url") or "").strip() if tool_name == "navigate" else ""
                        if url_to_open:
                            inflight.os_dispatched = True
                            self._mark_agent_keyboard_busy(0.6)
                            if control is not None and control.target is not None:
                                await _race_abort(
                                    asyncio.to_thread(control.keyboard, "press_keys", {"keys": "cmd,l"}),
                                    phase="executing_navigate_focus_url",
                                )
                                await _abortable_sleep(0.06, phase="executing_navigate_settle_url")
                                r_nav_t = await _race_abort(
                                    asyncio.to_thread(control.keyboard, "type_text", {"text": url_to_open}),
                                    phase="executing_navigate_type_url",
                                )
                                await _abortable_sleep(0.04, phase="executing_navigate_pre_submit")
                                r_nav_k = await _race_abort(
                                    asyncio.to_thread(control.keyboard, "press_keys", {"keys": "return"}),
                                    phase="executing_navigate_submit",
                                )
                            else:
                                from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

                                await _race_abort(
                                    asyncio.to_thread(execute_live_desktop_tool, "press_keys", {"keys": "cmd,l"}),
                                    phase="executing_navigate_focus_url",
                                )
                                await _abortable_sleep(0.06, phase="executing_navigate_settle_url")
                                r_nav_t = await _race_abort(
                                    asyncio.to_thread(execute_live_desktop_tool, "type_text", {"text": url_to_open}),
                                    phase="executing_navigate_type_url",
                                )
                                r_nav_k = await _race_abort(
                                    asyncio.to_thread(execute_live_desktop_tool, "press_keys", {"keys": "return"}),
                                    phase="executing_navigate_submit",
                                )
                            action_ok = bool((r_nav_t and r_nav_t.get("ok")) and (r_nav_k and r_nav_k.get("ok")))
                            exec_error = str((r_nav_t or {}).get("error") or (r_nav_k or {}).get("error") or "")
                        elif control is not None:
                            t_tab0 = time.monotonic()
                            browser_arg = str(tool_args.get("browser") or "")
                            match_query = str(tool_args.get("match") or tool_args.get("name") or "")
                            expect_unique_flag = bool(tool_args.get("expect_unique", True))
                            req = TabRequest(control, match_query, browser_arg, expect_unique=expect_unique_flag)
                            tab, tab_err = await _race_abort(
                                asyncio.to_thread(req.lookup),
                                phase="executing_navigate_tab_lookup",
                            )
                            tab_lookup_ms = (time.monotonic() - t_tab0) * 1000.0
                            phase_timings["tree_acquisition_and_serialization_ms"] += tab_lookup_ms
                            step_ax_cache["loaded"] = True
                            step_ax_cache["tree_tokens"] = max(
                                int(step_ax_cache.get("tree_tokens") or 0),
                                estimate_text_tokens(json.dumps({"tabs": req.available_tabs[:16]}, ensure_ascii=False)),
                            )
                            step_ax_cache["attempt_info"] = {
                                "attempted": True,
                                "element_count": len(req.available_tabs),
                                "tab_count": len(req.available_tabs),
                                "fallback_reason": "",
                            }
                            if not tab:
                                if tab_err == "ambiguous_tab":
                                    amb_cands = []
                                    for c_tab in req.candidates[:8]:
                                        cx_t, cy_t = c_tab.point if c_tab.point is not None else (0, 0)
                                        ct_obj = ResolvedTarget(
                                            x=int(cx_t),
                                            y=int(cy_t),
                                            label=str(c_tab.title),
                                            via="ax",
                                            role="AXTab",
                                            display_id=str(self.displays[0].display_id) if self.displays else "1",
                                            width=120,
                                            height=28,
                                            tree_path=f"Browser > AXTab[{c_tab.title!r}]",
                                            match_status="unique",
                                            candidate_count=1,
                                            origin_via="ax",
                                        )
                                        r_id = f"@{resolver.register_ref(ct_obj)}"
                                        amb_cands.append({
                                            "ref_id": r_id,
                                            "label": str(c_tab.title),
                                            "clean_title": clean_tab_title(c_tab.title),
                                            "url": str(getattr(c_tab, "url", "") or ""),
                                            "role": "AXTab",
                                            "tree_path": ct_obj.tree_path,
                                            "bounds": _format_bounds(int(cx_t), int(cy_t), 120, 28),
                                            "display_id": ct_obj.display_id,
                                        })
                                    return _finalize_response(
                                        ok=False,
                                        status="refused_ambiguous",
                                        targeting_source="tree",
                                        match_status="ambiguous",
                                        located_target=None,
                                        candidates=amb_cands,
                                        near_misses=[],
                                        scroll_state=None,
                                        contradicted_goal=None,
                                        disagreement=None,
                                        post_fg=pre_fg,
                                        visual_changed=False,
                                        goal_verified="no",
                                        detail=f"Multiple matching browser tabs ({req.matched_count}) for {match_query!r}; refusing without choosing.",
                                        post_raw_frame=pre_raw,
                                        post_pil=pre_img,
                                        post_rects=pre_secure_rects,
                                        agent_behavior="asked",
                                        goal_gate_record=gate_pre,
                                        available_tabs=req.available_tabs,
                                        resolution_reason="ax_browser_tabs_ambiguous_multiple_matches",
                                        tab_fields={
                                            "matched_count": int(req.matched_count),
                                            "matched_title": "",
                                            "matched_url": "",
                                        },
                                    )
                                return _finalize_response(
                                    ok=False,
                                    status="refused_missing",
                                    targeting_source="tree",
                                    match_status="missing",
                                    located_target=None,
                                    candidates=[],
                                    near_misses=[],
                                    scroll_state=None,
                                    contradicted_goal=None,
                                    disagreement=None,
                                    post_fg=pre_fg,
                                    visual_changed=False,
                                    goal_verified="no",
                                    detail=(
                                        f"Browser tab {match_query!r} not found ({tab_err}). "
                                        + (f"Open tabs: {req.available_tabs[:10]}" if req.available_tabs else "No open Chromium tabs detected.")
                                    ),
                                    post_raw_frame=pre_raw,
                                    post_pil=pre_img,
                                    post_rects=pre_secure_rects,
                                    agent_behavior="stopped",
                                    goal_gate_record=gate_pre,
                                    available_tabs=req.available_tabs,
                                    resolution_reason="ax_browser_tabs_no_match",
                                    tab_fields={
                                        "matched_count": 0,
                                        "matched_title": "",
                                        "matched_url": "",
                                    },
                                )
                            tx_pt, ty_pt = tab.point if tab.point is not None else (0, 0)
                            t_disp = _display_containing_point(self.displays, tx_pt, ty_pt)
                            located_dict = {
                                "ref_id": f"@tab_{tab.target[1]}",
                                "label": str(tab.title),
                                "clean_title": clean_tab_title(tab.title),
                                "url": str(getattr(tab, "url", "") or ""),
                                "role": "AXTab",
                                "tree_path": f"Browser > AXTab[{tab.title!r}]",
                                "bounds": _format_bounds(int(tx_pt), int(ty_pt), 120, 28),
                                "display_id": str(t_disp.display_id) if t_disp is not None else (str(self.displays[0].display_id) if self.displays else "1"),
                            }
                            should_raise = (tool_name == "activate_browser_tab")
                            win_raised = False
                            if tab.selected:
                                if should_raise:
                                    inflight.os_dispatched = True
                                    win_raised = bool(
                                        await _race_abort(
                                            asyncio.to_thread(raise_browser_window, control, tab.target),
                                            phase="raising_browser_window",
                                        )
                                    )
                                action_ok = True
                            else:
                                inflight.os_dispatched = True
                                ok_p, tab_err = await _race_abort(
                                    asyncio.to_thread(req.press, True, raise_window=should_raise),
                                    phase="executing_navigate_tab_press",
                                )
                                win_raised = bool(should_raise and ok_p)
                                action_ok = bool(ok_p)
                                exec_error = str(tab_err or "")
                                if action_ok:
                                    await _abortable_sleep(0.08, phase="verifying_tab_selection")

                            readback_state: dict[str, Any] = {
                                "title": tab.title,
                                "clean_title": clean_tab_title(tab.title),
                                "url": str(getattr(tab, "url", "") or ""),
                                "selected": False,
                                "window_raised": win_raised,
                            }
                            if action_ok:
                                t_rb0 = time.monotonic()
                                rb = await asyncio.to_thread(read_active_tab_state, control, tab.target, browser_arg)
                                phase_timings["verifier_ms"] += (time.monotonic() - t_rb0) * 1000.0
                                rb_title = str(rb.get("title") or "")
                                rb_clean = str(rb.get("clean_title") or clean_tab_title(rb_title))
                                rb_url = str(rb.get("url") or getattr(tab, "url", "") or "")
                                rb_sel = bool(rb.get("selected")) and (
                                    rb_clean.casefold() == clean_tab_title(tab.title).casefold()
                                    or rb_title == tab.title
                                )
                                readback_state = {
                                    "title": rb_title or tab.title,
                                    "clean_title": rb_clean or clean_tab_title(tab.title),
                                    "url": rb_url,
                                    "selected": rb_sel,
                                    "window_raised": win_raised,
                                }
                                if rb_sel:
                                    text_verified = True
                                    skip_post_ax_crawl = True
                                    located_dict["url"] = rb_url
                            step_tab_fields = {
                                "matched_count": max(1, int(req.matched_count or 1)),
                                "matched_title": readback_state["clean_title"] or clean_tab_title(tab.title),
                                "matched_url": readback_state["url"],
                                "active_tab_readback": readback_state,
                            }
                    elif tool_name == "focus_window":
                        inflight.os_dispatched = True
                        wanted_proc = str(tool_args.get("process_name") or "").strip()
                        await _ensure_step_tree(preferred_owner=wanted_proc)
                        sel_r = None
                        if control is not None and hasattr(control, "activate"):
                            sel_r = await _race_abort(
                                asyncio.to_thread(control.activate, wanted_proc),
                                phase="executing_focus_window",
                            )
                        if sel_r and sel_r.get("ok") and sel_r.get("activated"):
                            action_ok = True
                            skip_post_ax_crawl = True
                        else:
                            from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

                            fw_r = await _race_abort(
                                asyncio.to_thread(execute_live_desktop_tool, "focus_window", dict(tool_args)),
                                phase="executing_focus_window",
                            )
                            action_ok = bool((fw_r and fw_r.get("ok")) or (sel_r and sel_r.get("ok")))
                            exec_error = "" if action_ok else str((fw_r or {}).get("error") or "")
                            skip_post_ax_crawl = True
                    elif tool_name == "launch_app":
                        from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

                        inflight.os_dispatched = True
                        la_r = await _race_abort(
                            asyncio.to_thread(execute_live_desktop_tool, "launch_app", dict(tool_args)),
                            phase="executing_launch_app",
                        )
                        action_ok = bool(la_r.get("ok"))
                        exec_error = str(la_r.get("error") or "")
                    elif tool_name == "click" and px is not None and py is not None:
                        if (
                            control is not None
                            and ctx.last_click is not None
                            and ctx.last_click[0] == control.target
                            and win_before_sig is not None
                            and not WindowControl.visual_changed(win_before_sig, ctx.last_click[2])
                            and math.dist(ctx.last_click[1], (px, py)) <= 12
                        ):
                            action_ok = False
                            exec_error = "Repeated click at unchanged coordinates blocked; choose another control or action."
                        else:
                            act_sub = str(tool_args.get("action") or "click")
                            inflight.os_dispatched = True
                            r_bg = await _race_abort(
                                asyncio.to_thread(bg.click, px, py, act_sub),
                                phase="executing_click",
                                progress=f"{act_sub} at ({px}, {py})",
                            )
                            action_ok = bool(r_bg and r_bg.get("ok"))
                            exec_error = str((r_bg or {}).get("error") or "")
                            if action_ok:
                                self.annotation_state.agent_cursor.pulse(act_sub)
                    elif tool_name in ("type_text", "fill"):
                        if px is not None and py is not None:
                            inflight.os_dispatched = True
                            await _race_abort(
                                asyncio.to_thread(bg.click, px, py, "click"),
                                phase="executing_type_focus_click",
                            )
                            await _abortable_sleep(0.06, phase="executing_type_focus_settle")
                        self._mark_agent_keyboard_busy(0.45)
                        inflight.os_dispatched = True
                        if control is not None and control.target is not None:
                            r_kb = await _race_abort(
                                asyncio.to_thread(control.keyboard, "type_text", {"text": str(tool_args.get("text") or "")}),
                                phase="executing_type",
                            )
                        else:
                            from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

                            r_kb = await _race_abort(
                                asyncio.to_thread(execute_live_desktop_tool, "type_text", {"text": str(tool_args.get("text") or "")}),
                                phase="executing_type",
                            )
                        action_ok = bool(r_kb and r_kb.get("ok"))
                        text_verified = bool(r_kb and r_kb.get("text_verified"))
                        exec_error = str((r_kb or {}).get("error") or "")
                        if action_ok and tool_name == "fill" and tool_args.get("keys") and control is not None:
                            self._mark_agent_keyboard_busy(0.35)
                            await _race_abort(
                                asyncio.to_thread(control.keyboard, "press_keys", {"keys": str(tool_args["keys"])}),
                                phase="executing_fill_submit_key",
                            )
                    elif tool_name == "press_keys":
                        self._mark_agent_keyboard_busy(0.35)
                        inflight.os_dispatched = True
                        if control is not None and control.target is not None:
                            r_pk = await _race_abort(
                                asyncio.to_thread(control.keyboard, "press_keys", {"keys": str(tool_args.get("keys") or "")}),
                                phase="executing_key",
                            )
                        else:
                            from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

                            r_pk = await _race_abort(
                                asyncio.to_thread(execute_live_desktop_tool, "press_keys", {"keys": str(tool_args.get("keys") or "")}),
                                phase="executing_key",
                            )
                        action_ok = bool(r_pk and r_pk.get("ok"))
                        exec_error = str((r_pk or {}).get("error") or "")
                    elif tool_name == "scroll":
                        inflight.os_dispatched = True
                        r_sc = await _race_abort(
                            asyncio.to_thread(
                                bg.scroll,
                                px,
                                py,
                                str(tool_args.get("direction") or "down"),
                                int(tool_args.get("amount") or 3),
                            ),
                            phase="executing_scroll",
                        )
                        action_ok = bool(r_sc and r_sc.get("ok"))
                        exec_error = str((r_sc or {}).get("error") or "")
                else:
                    exec_error = "No background input or tool executor available on this platform."
                    action_ok = False

            phase_timings["dispatch_ms"] += max(0.0, (time.monotonic() - t_disp0) * 1000.0)
            if is_mutating and action_ok:
                resolver.invalidate_cache()
                settle_dur = 0.06 if skip_post_ax_crawl else 0.14
                t_settle0 = time.monotonic()
                await _abortable_sleep(settle_dur, phase="post_action_settle")
                phase_timings["post_action_settle_ms"] += (time.monotonic() - t_settle0) * 1000.0

            if inflight.aborted or inflight.abort_async_event.is_set() or ctx.interrupted_flag:
                raise _ActuatorAbortedError(
                    reason=inflight.reason or "double_escape",
                    phase=inflight.phase,
                    progress=inflight.progress,
                    os_dispatched=inflight.os_dispatched,
                )
        except _ActuatorAbortedError as abort_exc:
            abort_elapsed_ms = round((time.monotonic() - inflight.started_mono) * 1000.0, 1)
            if transient_annotation_added:
                try:
                    self.annotation_state.clear(clear_backdrop=False)
                except Exception:
                    pass
            abort_raw = await asyncio.to_thread(cap_fn) if cap_fn is not None else pre_raw
            abort_img, abort_rects = self._decode_pil(abort_raw)
            abort_fg = await asyncio.to_thread(self._inspect_foreground)
            _reset_after_abort(abort_fg)
            trig = abort_exc.reason or inflight.reason or "double_escape"
            prog = abort_exc.progress or inflight.progress or f"aborted after {abort_elapsed_ms}ms"
            interrupted_meta = {
                "what_was_interrupted": inflight.action_desc,
                "verb": raw_verb,
                "tool_name": tool_name,
                "target": str((located_dict or {}).get("label") or eff_query or ""),
                "phase": abort_exc.phase,
                "progress": prog,
                "elapsed_ms": abort_elapsed_ms,
                "os_input_dispatched_before_abort": bool(abort_exc.os_dispatched),
                "trigger": trig,
                "user_intervened": True,
                "hard_stop": True,
            }
            detail_msg = (
                f"Interrupted by user ({trig}): aborted {inflight.action_desc!r} mid-flight "
                f"during {abort_exc.phase} ({prog}; acted=False)."
            )
            return _finalize_response(
                ok=False,
                status="interrupted_by_user",
                targeting_source=targeting_source,
                match_status=match_status,
                located_target=located_dict,
                candidates=[],
                near_misses=[],
                scroll_state=None,
                contradicted_goal=None,
                disagreement=None,
                post_fg=abort_fg,
                visual_changed=False,
                goal_verified="no",
                detail=detail_msg,
                post_raw_frame=abort_raw if abort_raw is not None else pre_raw,
                post_pil=abort_img if abort_img is not None else pre_img,
                post_rects=abort_rects if abort_rects else pre_secure_rects,
                agent_behavior="stopped",
                goal_gate_record=gate_pre,
                acted=False,
                interrupted_info=interrupted_meta,
            )
        finally:
            if ptr_watch_task is not None and not ptr_watch_task.done():
                ptr_watch_task.cancel()
            if lease_token is not None:
                desktop_acting_lease.release(lease_token)
            with self._lock:
                if self._inflight is inflight:
                    self._inflight = None

        # 8) Capture post-action frame + foreground state + WindowControl visual diff + Mandatory Verifier
        t_ver0 = time.monotonic()
        post_raw = await asyncio.to_thread(cap_fn) if cap_fn is not None else None
        post_img, post_secure_rects = self._decode_pil(post_raw)
        post_fg = await asyncio.to_thread(self._inspect_foreground)

        if tool_name == "focus_window" and action_ok:
            wanted_p = str(tool_args.get("process_name") or "").strip().casefold()
            fg_now = str(post_fg.get("frontmost_owner") or "").strip().casefold()
            if wanted_p and fg_now and (wanted_p in fg_now or fg_now in wanted_p):
                text_verified = True

        win_after_sig: Optional[bytes] = None
        if control is not None and control.target is not None and not skip_post_ax_crawl:
            try:
                win_after_sig = await asyncio.to_thread(control.signature)
            except AttributeError:
                win_after_sig = None

        post_sig = (
            await asyncio.to_thread(WindowControl.signature_from_image, post_img)
            if post_img is not None
            else None
        )

        if overlay_changed:
            visual_changed = True
            ax_added_labels: list[str] = []
        else:
            ax_added_labels = []
            win_grid_changed = (
                bool(WindowControl.visual_changed(win_before_sig, win_after_sig))
                if (win_before_sig is not None and win_after_sig is not None)
                else False
            )
            frame_grid_changed = (
                bool(WindowControl.visual_changed(pre_sig, post_sig))
                if (pre_sig is not None and post_sig is not None)
                else False
            )
            box_crop_changed = (
                False
                if (win_grid_changed or frame_grid_changed)
                else await asyncio.to_thread(
                    self._box_averaged_crop_changed,
                    pre_img,
                    post_img,
                    focus_xy=(found.x, found.y) if found is not None else None,
                    displays=self.displays,
                )
            )
            title_or_owner_changed = bool(
                action_ok
                and (
                    pre_fg.get("window_title") != post_fg.get("window_title")
                    or pre_fg.get("frontmost_owner") != post_fg.get("frontmost_owner")
                )
            )
            already_changed = bool(
                win_grid_changed
                or frame_grid_changed
                or box_crop_changed
                or title_or_owner_changed
                or (skip_post_ax_crawl and text_verified)
            )
            ax_state_changed = False
            raw_post_ax: list[AXElement] = []
            _eff_ver_cond = str(verify_condition or locked_goal.success_condition or "")
            _needs_post_ax_semantic = bool(
                is_mutating
                and not skip_post_ax_crawl
                and re.search(
                    r"(?i)\b(detail\s+view|thread|conversation|email|message|inbox|sender|subject|body|"
                    r"open(?:ed|s)?\s+(?:the\s+|an?\s+|top\s+|first\s+)?(?:email|thread|message|row|view|detail|inbox))\b",
                    _eff_ver_cond,
                )
            )
            if is_mutating and not skip_post_ax_crawl and ((pre_ax_pairs and not already_changed) or _needs_post_ax_semantic):
                try:
                    def _collect_post_ax_once() -> Sequence[AXElement]:
                        if ax_fn_snap is collect_macos_ax_elements:
                            return collect_macos_ax_elements(
                                self.displays,
                                preferred_owner=target_ax_owner,
                            )
                        return ax_fn_snap(self.displays)

                    if _needs_post_ax_semantic:
                        def _semantic_receipt_pred(els_now: Sequence[AXElement]) -> tuple[bool, str]:
                            web_now = [e for e in els_now if "AXWebArea" in (e.tree_path or "") or e.is_frontmost]
                            btns = {str(e.label or "").strip().casefold() for e in web_now if e.role == "AXButton"}
                            chks = {str(e.label or "").strip().casefold() for e in web_now if e.role == "AXCheckBox"}
                            wants_thr = bool(re.search(r"(?i)\b(thread|detail\s+view|conversation|email.*open|open.*email|opened.*email|sender)\b", _eff_ver_cond))
                            wants_inb = bool(re.search(r"(?i)\b(inbox\s+list|return(?:ed)?\s+to\s+(?:the\s+)?inbox|back\s+in\s+(?:the\s+)?inbox)\b", _eff_ver_cond))
                            if wants_thr and not wants_inb:
                                hits = btns & {"back", "reply", "reply all", "forward", "read summary", "mark as unread", "print"}
                                if len(hits) >= 2 and "select all messages" not in chks:
                                    return True, "thread_view_ready"
                            elif wants_inb:
                                if ("select all messages" in chks or ("refresh" in btns and "summarize all" in btns)) and "reply" not in btns:
                                    return True, "inbox_list_ready"
                            return False, ""

                        receipt = await asyncio.to_thread(
                            wait_for_ax_action_receipt,
                            _collect_post_ax_once,
                            _semantic_receipt_pred,
                            timeout_s=0.18 if ax_fn_snap is not collect_macos_ax_elements else 0.32,
                            poll_s=0.015,
                        )
                        raw_post_ax = list(receipt.elements)
                        step_action_receipt_ms[0] = receipt.elapsed_ms
                        phase_timings["action_receipt_ms"] = receipt.elapsed_ms
                    else:
                        raw_post_ax = list(await asyncio.to_thread(_collect_post_ax_once))

                    if raw_post_ax and post_fg.get("frontmost_owner"):
                        self._scene_graph.update(
                            owner=str(post_fg.get("frontmost_owner") or ""),
                            window_title=str(post_fg.get("window_title") or ""),
                            elements=raw_post_ax,
                        )
                    if pre_ax_pairs:
                        post_ax_pairs = {
                            (e.role, e.label.strip())
                            for e in raw_post_ax
                            if e.label and e.label.strip() and (not target_ax_owner or not e.owner or e.owner.casefold() == target_ax_owner.casefold())
                        }
                        added_pairs = post_ax_pairs - pre_ax_pairs
                        removed_pairs = pre_ax_pairs - post_ax_pairs
                        ax_state_changed = bool(added_pairs or removed_pairs)
                        ax_added_labels = sorted({lbl for (_r, lbl) in added_pairs if lbl})[:4]
                except Exception:
                    ax_state_changed = False
                    raw_post_ax = []

            visual_changed = bool(already_changed or ax_state_changed)

        if control is not None and tool_name == "click" and found is not None and win_before_sig is not None:
            ctx.last_click = (control.target, (found.x, found.y), win_before_sig)

        with self._lock:
            if post_fg.get("frontmost_owner"):
                ctx.last_foreground_owner = post_fg["frontmost_owner"]
            if post_fg.get("window_title"):
                ctx.last_foreground_title = post_fg["window_title"]

        goal_verified, verify_detail = await self._run_post_verifier(
            condition=verify_condition or locked_goal.success_condition,
            tool_name=tool_name,
            target_label=str((located_dict or {}).get("label") or eff_query or ""),
            target_role=str((located_dict or {}).get("role") or ""),
            action_ok=action_ok,
            visual_changed=visual_changed,
            text_verified=text_verified,
            is_annotation=is_annotation,
            post_img=post_img,
            pre_fg=pre_fg,
            post_fg=post_fg,
            verifier_token_box=verifier_tokens,
            pre_ax_pairs=pre_ax_pairs,
            post_ax_elements=raw_post_ax if not overlay_changed else None,
        )
        phase_timings["verifier_ms"] += (time.monotonic() - t_ver0) * 1000.0
        unexpected_fg_post = bool(
            action_ok
            and tool_name in ("click", "double_click", "right_click", "type_text", "fill", "press_keys", "scroll", "drag")
            and str(pre_fg.get("frontmost_owner") or "").strip()
            and str(post_fg.get("frontmost_owner") or "").strip()
            and str(pre_fg.get("frontmost_owner") or "").strip().casefold()
            != str(post_fg.get("frontmost_owner") or "").strip().casefold()
        )
        dispatched_ok = bool(action_ok)
        if unexpected_fg_post:
            goal_verified = "no"
            action_ok = False
        if not action_ok and exec_error:
            verify_detail = exec_error
        elif action_ok and ax_added_labels and goal_verified == "yes":
            verify_detail = f"{verify_detail.rstrip('.')} (AX updated: {', '.join(ax_added_labels)})."

        if goal_verified == "vision_unavailable":
            return _finalize_response(
                ok=False,
                status="vision_unavailable",
                targeting_source=(
                    targeting_source
                    if needs_resolution
                    else ("tree" if tool_name in ("activate_browser_tab", "select_browser_tab", "navigate", "focus_window") else "fallback")
                ),
                match_status=match_status if needs_resolution else "unique",
                located_target=located_dict,
                candidates=[],
                near_misses=[],
                scroll_state=None,
                contradicted_goal=None,
                disagreement=None,
                post_fg=post_fg,
                visual_changed=visual_changed,
                goal_verified="unverified",
                detail=verify_detail,
                post_raw_frame=post_raw,
                post_pil=post_img,
                post_rects=post_secure_rects,
                agent_behavior="stopped",
                goal_gate_record=gate_pre,
                acted=bool(action_ok),
                vision_error={
                    "status": "vision_unavailable",
                    "failed_phase": "verification",
                    "attempts": 3,
                    "retries": 2,
                    "max_retries": 2,
                    "cause": "empty_verifier_vision_response",
                },
                unverified_reason=verify_detail,
                failed_phase="verification",
                tab_fields=step_tab_fields,
            )

        if isinstance(step_tab_fields, Mapping) and step_tab_fields.get("active_tab_readback"):
            rb_info = step_tab_fields["active_tab_readback"]
            if goal_verified == "yes":
                rb_url_s = str(rb_info.get("url") or "")
                verify_detail = (
                    f"AX active-tab readback verified title={rb_info.get('clean_title') or rb_info.get('title')!r}"
                    + (f", url={rb_url_s!r}." if rb_url_s else " (URL not exposed on mock window).")
                )

        # Item 6 / AC F: an unclear/unverified verifier result is NEVER counted or reported as ok/pass!
        final_ok = bool(action_ok and goal_verified != "unverified" and not unexpected_fg_post)
        final_status = (
            "unexpected_foreground"
            if unexpected_fg_post
            else (
                "acted_verified"
                if (final_ok and goal_verified == "yes")
                else ("unverified" if goal_verified == "unverified" else "acted_unverified")
            )
        )
        return _finalize_response(
            ok=final_ok,
            status=final_status,
            targeting_source=(
                targeting_source
                if needs_resolution
                else ("tree" if tool_name in ("activate_browser_tab", "select_browser_tab", "navigate", "focus_window") else "fallback")
            ),
            match_status=match_status if needs_resolution else "unique",
            located_target=located_dict,
            candidates=[],
            near_misses=[],
            scroll_state=None,
            contradicted_goal=None,
            disagreement=(
                {
                    "reason": "unexpected_foreground_post_action",
                    "expected_owner": str(pre_fg.get("frontmost_owner") or ""),
                    "actual_owner": str(post_fg.get("frontmost_owner") or ""),
                    "actual_title": str(post_fg.get("window_title") or ""),
                    "targeting_source": targeting_source,
                }
                if unexpected_fg_post
                else None
            ),
            post_fg=post_fg,
            visual_changed=visual_changed,
            goal_verified=goal_verified,
            detail=verify_detail,
            post_raw_frame=post_raw,
            post_pil=post_img,
            post_rects=post_secure_rects,
            agent_behavior="acted" if (action_ok and not unexpected_fg_post) else "stopped",
            goal_gate_record=gate_pre,
            acted=bool(dispatched_ok),
            unverified_reason=verify_detail if goal_verified == "unverified" else "",
            tab_fields=step_tab_fields,
            unexpected_foreground=unexpected_fg_post,
        )
