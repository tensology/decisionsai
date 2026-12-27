"""``base_jump_flight`` - Start, inspect, pause, resume, and stop Basejump Flight Plans.

Lets the Orchestrator compile general-use multi-step supervision requests
("watch Antigravity/Codex, work through threads, and carry on") into a live
event-driven Flight Plan managed by ``FlightPlanManager`` over ``ActuatorRpcClient``.
"""

from __future__ import annotations

import json
from typing import Any, Literal, Mapping, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.actuator_ipc import ActuatorRpcClient


class BaseJumpFlightInput(BaseModel):
    action: Literal["start", "status", "pause", "resume", "stop"] = Field(
        description="Lifecycle action: start a new Flight Plan, check status, pause, resume, or stop."
    )
    plan_id: Optional[str] = Field(
        default=None,
        description="Target Flight Plan ID (omit on stop/pause/resume/status to target all active plans).",
    )
    title: Optional[str] = Field(
        default=None,
        description="Human-readable title when action='start' (e.g. 'Watch Codex and Antigravity threads').",
    )
    goal: Optional[dict[str, Any]] = Field(
        default=None,
        description="Goal object {verb, target, success_condition, prohibited_actions} when action='start'.",
    )
    autonomy_level: Literal["L1_watch", "L2_copilot", "L3_autopilot", "L4_shadow"] = Field(
        default="L2_copilot",
        description="Autonomy level: L1_watch (notify only), L2_copilot (default, safe local steps), L3_autopilot, L4_shadow.",
    )
    background_only: bool = Field(
        default=True,
        description="When True, physical mouse movement outside the target window will not abort the Flight Plan.",
    )
    watchers: Optional[list[dict[str, Any]]] = Field(
        default=None,
        description="Zero-token watchers: transcript_tail ({kind, paths}), idle_timeout ({kind, idle_seconds}), ax_mutation ({kind, pid}).",
    )
    rules: Optional[list[dict[str, Any]]] = Field(
        default=None,
        description="Event-Condition-Action rules ({rule_id, on_event, signal_match, pattern, steps, escalate}).",
    )
    max_steps: int = Field(default=50, description="Hard step budget ceiling for this Flight Plan.")
    max_usd: float = Field(default=0.50, description="Hard USD budget ceiling for this Flight Plan.")
    max_duration_s: float = Field(default=1800.0, description="Hard wall-clock duration ceiling in seconds.")
    reason: Optional[str] = Field(default=None, description="Optional reason for pause/resume/stop.")


class BaseJumpFlightTool(BaseTool):
    """Orchestrator lifecycle tool for starting, monitoring, pausing, resuming, and stopping Flight Plans."""

    name: str = "base_jump_flight"
    description: str = (
        "Start, inspect, pause, resume, or stop a Basejump Flight Plan for event-driven multi-step desktop supervision "
        "(e.g. watching Antigravity/Codex threads and continuing safely). "
        "Stopping via Double-Escape (Esc x2), voice/text ('stop doing what you're doing'), or action='stop' "
        "immediately tears down all watchers, aborts in-flight batches, releases the desktop acting lease, and clears overlays."
    )
    args_schema: type[BaseModel] = BaseJumpFlightInput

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

    def _build_rpc(
        self,
        *,
        action: str,
        plan_id: Optional[str] = None,
        title: Optional[str] = None,
        goal: Optional[Mapping[str, Any]] = None,
        autonomy_level: str = "L2_copilot",
        background_only: bool = True,
        watchers: Optional[list[dict[str, Any]]] = None,
        rules: Optional[list[dict[str, Any]]] = None,
        max_steps: int = 50,
        max_usd: float = 0.50,
        max_duration_s: float = 1800.0,
        reason: Optional[str] = None,
    ) -> tuple[str, dict[str, Any]]:
        if action == "start":
            plan_payload: dict[str, Any] = {
                "title": title or "Basejump Flight Plan",
                "autonomy_level": autonomy_level,
                "background_only": bool(background_only),
                "watchers": list(watchers or []),
                "rules": list(rules or []),
                "max_steps": int(max_steps),
                "max_usd": float(max_usd),
                "max_duration_s": float(max_duration_s),
            }
            if plan_id:
                plan_payload["plan_id"] = plan_id
            if goal:
                plan_payload["goal"] = dict(goal)
            return "flight_start", {"plan": plan_payload}
        if action == "status":
            return "flight_status", {"plan_id": plan_id}
        if action == "pause":
            return "flight_pause", {"plan_id": plan_id, "reason": reason or "orchestrator_pause"}
        if action == "resume":
            return "flight_resume", {"plan_id": plan_id, "reason": reason or "orchestrator_resume"}
        return "flight_stop", {"plan_id": plan_id, "reason": reason or "orchestrator_stop"}

    def _run(self, **kwargs: Any) -> str:
        method, params = self._build_rpc(**kwargs)
        result = self._get_client().request_sync(method, params)
        return json.dumps(result, ensure_ascii=False)

    async def _arun(self, **kwargs: Any) -> str:
        method, params = self._build_rpc(**kwargs)
        result = await self._get_client().request_async(method, params)
        return json.dumps(result, ensure_ascii=False)


__all__ = ["BaseJumpFlightInput", "BaseJumpFlightTool"]
