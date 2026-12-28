"""``base_jump_act`` — Orchestrator screen perception, targeting, actuation, and verification tool.

Exposes Basejump's socket-free ``BaseJumpActuator`` across the GUI/agent process
boundary via ``ActuatorRpcClient`` without opening any S2S WebSocket, without
suspending the Orchestrator's microphone, and without holding screenshots in
Orchestrator context unless ``request_frame=True`` is explicitly requested.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal, Mapping, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.actuator_ipc import ActuatorRpcClient

logger = logging.getLogger(__name__)


class BaseJumpGoalInput(BaseModel):
    """Fixed immutable goal object written once at ``run_id`` start."""

    verb: str = Field(
        description=(
            "Primary goal verb for this run (e.g. 'click', 'draw', 'type', 'fill', "
            "'activate_browser_tab', 'select_browser_tab', 'focus_window', 'find', 'check', 'scroll', 'collaborate'). "
            "Immutable once run_id starts."
        )
    )
    target: str = Field(
        description="High-level target of the run (e.g. 'Downloads folder in Finder' or 'Subject field in Mailshot')."
    )
    success_condition: str = Field(
        description="Concrete observable condition proving the run's goal succeeded on screen."
    )
    prohibited_actions: list[str] = Field(
        default_factory=list,
        description=(
            "ONLY explicit prohibitions stated by the operator (e.g. ['delete', 'send']). "
            "Leave empty [] when the operator stated no prohibitions; NEVER invent unstated prohibitions."
        ),
    )


class BaseJumpStepInput(BaseModel):
    """Single atomic screen instruction for Basejump to locate, act on, and verify."""

    verb: Literal[
        "click",
        "double_click",
        "right_click",
        "hover",
        "drag",
        "draw",
        "annotate_screen",
        "clear_annotations",
        "type",
        "fill",
        "key",
        "scroll",
        "navigate",
        "activate_browser_tab",
        "select_browser_tab",
        "focus_window",
        "launch_app",
        "find",
        "check",
        "wait",
        "zoom",
    ] = Field(description="Atomic action verb to perform in this single step.")
    target_query: Optional[str] = Field(
        default=None,
        description="Semantic description or visible label of the UI target (omit if acting by ref_id).",
    )
    match: Optional[str] = Field(
        default=None,
        description=(
            "URL or title substring to match when verb is 'activate_browser_tab' / 'select_browser_tab' "
            "(may also include positional hints such as 'Mailshot, third from left')."
        ),
    )
    browser: Optional[str] = Field(
        default=None,
        description="Optional target browser name for 'activate_browser_tab' (e.g. 'Brave Browser', 'Brave', 'Google Chrome').",
    )
    expect_unique: bool = Field(
        default=True,
        description=(
            "Uniqueness expectation for 'activate_browser_tab': when True (default), >1 matching tab refuses "
            "with status='refused_ambiguous' and returns candidates[] without guessing."
        ),
    )
    ref_id: Optional[str] = Field(
        default=None,
        description="Exact '@tN' element reference returned by a prior step or candidates[] list.",
    )
    role_hint: Optional[str] = Field(
        default=None,
        description="Optional AX/UI role hint (e.g. 'button', 'textfield', 'row', 'tab', 'folder').",
    )
    ordinal: Optional[str] = Field(
        default=None,
        description="Optional spatial or list ordinal (e.g. 'first', 'second', 'top', 'left').",
    )
    text: Optional[str] = Field(
        default=None,
        description="Text to type (for 'type'/'fill'), callout caption (for 'draw'), or visual question (for 'check').",
    )
    keys: Optional[str] = Field(
        default=None,
        description="Keyboard shortcut or key name for 'key' or post-fill submit (e.g. 'cmd+f', 'escape', 'enter').",
    )
    annotation_kind: Optional[str] = Field(
        default=None,
        description="Overlay annotation shape when verb is 'draw' ('arrow', 'box', 'circle', 'highlight', 'step', 'card', 'label').",
    )
    direction: Optional[str] = Field(
        default=None,
        description="Scroll direction when verb is 'scroll' ('down', 'up', 'left', 'right').",
    )
    amount: Optional[int] = Field(
        default=None,
        description="Scroll ticks when verb is 'scroll' (default 3).",
    )
    to_target_query: Optional[str] = Field(
        default=None,
        description="Destination UI target description when verb is 'drag'.",
    )
    to_ref_id: Optional[str] = Field(
        default=None,
        description="Destination '@tN' element reference when verb is 'drag'.",
    )
    duration_ms: Optional[int] = Field(
        default=None,
        description="Duration in milliseconds when verb is 'wait' or 'drag' (default 250 for wait, 320 for drag).",
    )
    ms: Optional[int] = Field(
        default=None,
        description="Wait duration in milliseconds when verb is 'wait'.",
    )
    from_x: Optional[int] = Field(default=None, description="Optional drag start X on shared displays.")
    from_y: Optional[int] = Field(default=None, description="Optional drag start Y on shared displays.")
    to_x: Optional[int] = Field(default=None, description="Optional drag end X on shared displays.")
    to_y: Optional[int] = Field(default=None, description="Optional drag end Y on shared displays.")
    x: Optional[int] = Field(default=None, description="Normalized 0-1000 crop left X when verb is 'zoom'.")
    y: Optional[int] = Field(default=None, description="Normalized 0-1000 crop top Y when verb is 'zoom'.")
    w: Optional[int] = Field(default=None, description="Normalized 10-500 crop width when verb is 'zoom'.")
    h: Optional[int] = Field(default=None, description="Normalized 10-500 crop height when verb is 'zoom'.")
    quality: Optional[int] = Field(default=None, description="Optional JPEG quality (default 92) when verb is 'zoom'.")
    is_stepper: bool = Field(
        default=False,
        description="Set True when intentionally repeating a stepper click (e.g. calendar next month, up to 12x).",
    )
    declared_effect: Optional[str] = Field(
        default=None,
        description="Optional model-declared risk category ('pay'|'delete'|'run'|'send'|'move'|'agree'|'none'); monotonic floor.",
    )
    expected_window_owner: Optional[str] = Field(
        default=None,
        description="Optional expected foreground app name (e.g. 'Finder', 'Brave Browser') to guard against window switches.",
    )
    expected_window_title: Optional[str] = Field(
        default=None,
        description="Optional expected foreground window title substring.",
    )
    rebase: bool = Field(
        default=False,
        description="Set True on the follow-up step after rebasing on a stale/changed observed_context.",
    )


class BaseJumpActInput(BaseModel):
    """Structured input contract for ``base_jump_act``."""

    run_id: str = Field(
        description="Stable identifier grouping all steps of one multi-step screen run (e.g. 'run-finder-01')."
    )
    goal: BaseJumpGoalInput = Field(
        description="Immutable run goal written once at run_id start and passed unchanged on each step of run_id."
    )
    step: Optional[BaseJumpStepInput] = Field(
        default=None,
        description="One atomic screen instruction to execute and verify (omit if providing `steps` batch).",
    )
    steps: Optional[list[BaseJumpStepInput]] = Field(
        default=None,
        description=(
            "Optional ordered micro-chain of 2-10 atomic steps executed locally in one RPC call "
            "with per-step SafetyGate and interrupt checks (faster than 1 LLM round-trip per click)."
        ),
    )
    stop_on_error: bool = Field(
        default=True,
        description="When `steps` is provided, halt the batch on the first refusal or failed step.",
    )
    verify_condition: str = Field(
        default="",
        description="Step-specific post-action verification check (defaults to goal.success_condition if empty).",
    )
    window_only: bool = Field(
        default=False,
        description="When True, enforce handle-pinned WindowOnlyGuard isolation so input cannot leave the pinned window.",
    )
    request_frame: bool = Field(
        default=False,
        description=(
            "Keep False by default so images stay out of Orchestrator context. "
            "Set True ONLY when a genuine visual distinction ('the white icon', 'next to the badge') cannot be decided from structured AX/post_state output."
        ),
    )


class BaseJumpActTool(BaseTool):
    """Callable Basejump screen actuator for the Orchestrator."""

    name: str = "base_jump_act"
    description: str = (
        "Act on or visually annotate any live macOS app or browser window on screen using Basejump's "
        "non-cursor-stealing background input, accessibility+vision target resolver, click-through overlay "
        "(arrows, circles, boxes, numbered steps, and high-contrast explanation cards), "
        "three-layer diagnostic recorder, and mandatory post-action verification. "
        "RULES: (1) One atomic step per call. (2) Write `goal` once per `run_id` and never invent "
        "`prohibited_actions` the user did not state. (3) For browser tabs, use `verb='activate_browser_tab'` "
        "with `match` (title or URL substring), `browser` (e.g. 'Brave Browser'), and `expect_unique=True` "
        "(activates the tab, raises its window, and verifies active title+URL by AX read-back without AppleScript). "
        "(4) Keep `request_frame=False` unless visual pixels are strictly required. "
        "(5) If `status == 'refused_ambiguous'`, inspect `candidates` and re-call with `step.ref_id` or a narrower `match`, "
        "or ask the user ONE clarifying question first - never guess. "
        "(6) If `status == 'refused_missing'`, check `near_misses`/`available_tabs`/`scroll_state` - never guess coordinates. "
        "(7) If `status == 'refused_goal_violation'`, follow `contradicted_goal.suggested_correction` instead of retrying. "
        "(8) If `status == 'refused_disagreement'`, read `actual_foreground_app`, `expected_app`, and execute `recommended_next_action` "
        "(e.g. `focus_window` on `expected_app`, then retry the original instruction). "
        "(9) If `status == 'vision_unavailable'`, note `failed_phase` and do NOT blindly retry vision; use AX tree verbs or report vision unavailable. "
        "(10) If `status == 'interrupted_by_user'` (`acted=false`), STOP immediately: do NOT retry or claim completion. "
        "(11) Never report task completion while `post_state.goal_verified != 'yes'`."
    )
    args_schema: type[BaseModel] = BaseJumpActInput

    event_queue: Optional[Any] = Field(default=None, exclude=True)
    command_queue: Optional[Any] = Field(default=None, exclude=True)
    confirmation_results_dict: Optional[Any] = Field(default=None, exclude=True)
    chat_manager: Optional[Any] = Field(default=None, exclude=True)
    rpc_client: Optional[Any] = Field(default=None, exclude=True)
    actuator: Optional[Any] = Field(default=None, exclude=True)
    socket_path: Optional[Any] = Field(default=None, exclude=True)

    def _get_client(self) -> ActuatorRpcClient:
        if isinstance(self.rpc_client, ActuatorRpcClient):
            return self.rpc_client
        client = ActuatorRpcClient(
            event_queue=self.event_queue,
            confirmation_results_dict=self.confirmation_results_dict,
            socket_path=self.socket_path,
            inprocess_actuator=self.actuator if isinstance(self.actuator, BaseJumpActuator) else None,
            allow_inprocess_fallback=True,
        )
        self.rpc_client = client
        return client

    @staticmethod
    def _coerce_mapping(obj: Any) -> dict[str, Any]:
        if isinstance(obj, BaseModel):
            return obj.model_dump(exclude_none=True)
        if isinstance(obj, Mapping):
            return {k: v for k, v in obj.items() if v is not None}
        return {}

    def act_structured(
        self,
        *,
        run_id: str,
        goal: BaseJumpGoalInput | Mapping[str, Any],
        step: Optional[BaseJumpStepInput | Mapping[str, Any]] = None,
        steps: Optional[list[BaseJumpStepInput | Mapping[str, Any]]] = None,
        stop_on_error: bool = True,
        verify_condition: str = "",
        request_frame: bool = False,
    ) -> dict[str, Any]:
        client = self._get_client()
        if steps:
            return client.act_batch(
                run_id=run_id,
                goal=self._coerce_mapping(goal),
                steps=[self._coerce_mapping(s) for s in steps],
                verify_condition=verify_condition,
                request_frame=bool(request_frame),
                stop_on_error=bool(stop_on_error),
            )
        return client.act(
            run_id=run_id,
            goal=self._coerce_mapping(goal),
            step=self._coerce_mapping(step),
            verify_condition=verify_condition,
            request_frame=bool(request_frame),
        )

    async def aact_structured(
        self,
        *,
        run_id: str,
        goal: BaseJumpGoalInput | Mapping[str, Any],
        step: Optional[BaseJumpStepInput | Mapping[str, Any]] = None,
        steps: Optional[list[BaseJumpStepInput | Mapping[str, Any]]] = None,
        stop_on_error: bool = True,
        verify_condition: str = "",
        request_frame: bool = False,
    ) -> dict[str, Any]:
        client = self._get_client()
        if steps:
            return await client.act_batch_async(
                run_id=run_id,
                goal=self._coerce_mapping(goal),
                steps=[self._coerce_mapping(s) for s in steps],
                verify_condition=verify_condition,
                request_frame=bool(request_frame),
                stop_on_error=bool(stop_on_error),
            )
        return await client.act_async(
            run_id=run_id,
            goal=self._coerce_mapping(goal),
            step=self._coerce_mapping(step),
            verify_condition=verify_condition,
            request_frame=bool(request_frame),
        )

    def _run(
        self,
        run_id: str,
        goal: BaseJumpGoalInput | Mapping[str, Any],
        step: Optional[BaseJumpStepInput | Mapping[str, Any]] = None,
        steps: Optional[list[BaseJumpStepInput | Mapping[str, Any]]] = None,
        stop_on_error: bool = True,
        verify_condition: str = "",
        request_frame: bool = False,
    ) -> str:
        result = self.act_structured(
            run_id=run_id,
            goal=goal,
            step=step,
            steps=steps,
            stop_on_error=stop_on_error,
            verify_condition=verify_condition,
            request_frame=request_frame,
        )
        return json.dumps(result, ensure_ascii=False)

    async def _arun(
        self,
        run_id: str,
        goal: BaseJumpGoalInput | Mapping[str, Any],
        step: Optional[BaseJumpStepInput | Mapping[str, Any]] = None,
        steps: Optional[list[BaseJumpStepInput | Mapping[str, Any]]] = None,
        stop_on_error: bool = True,
        verify_condition: str = "",
        request_frame: bool = False,
    ) -> str:
        result = await self.aact_structured(
            run_id=run_id,
            goal=goal,
            step=step,
            steps=steps,
            stop_on_error=stop_on_error,
            verify_condition=verify_condition,
            request_frame=request_frame,
        )
        return json.dumps(result, ensure_ascii=False)


__all__ = [
    "BaseJumpActInput",
    "BaseJumpActTool",
    "BaseJumpGoalInput",
    "BaseJumpStepInput",
]
