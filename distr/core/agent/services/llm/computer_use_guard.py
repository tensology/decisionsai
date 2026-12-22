"""Runtime guardrails for computer-use tool execution (single-action rule + 4-tier safety gate)."""

from __future__ import annotations

import json
from typing import Any, Mapping

from distr.core.safety.commands import Command, ExecutionMode
from distr.core.safety.computer_gate import GateVerdict, SafetyGate, contains_hard_deny_text, contains_line_break
from distr.core.instant_commands import parse_combo

_ACTIONING_COMPUTER_USE_TOOLS = {
    "base_jump_act",
    "mouse_movement",
    "mouse_actions",
    "move_to_element",
    "click_element_by_id",
    "drag_to",
    "scroll",
}

_TEXT_AND_KEY_COMPUTER_USE_TOOLS = {
    "type_text",
    "press_keys",
    "computer_use",
}


def _parse_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


def _is_actioning_computer_use_call(tool_name: str, args: dict[str, Any]) -> bool:
    if tool_name in _ACTIONING_COMPUTER_USE_TOOLS:
        return True
    if tool_name == "screenshot_analyzer":
        return bool(args.get("execute_action", False))
    return False


def evaluate_tool_call_safety(
    tool_name: str,
    args: dict[str, Any],
    *,
    mode: ExecutionMode = "background",
    target_element: Mapping[str, Any] | None = None,
    confirmations: bool = True,
) -> GateVerdict:
    """Evaluate a chat/workflow tool call through the 4-tier `SafetyGate`."""
    gate = SafetyGate(mode=mode, confirmations=confirmations)

    if tool_name == "type_text":
        text = str(args.get("text") or "")
        el_id = args.get("element_id")
        cmd = (
            Command("el_type", {"element": int(el_id), "text": text})
            if isinstance(el_id, int) and el_id >= 1
            else Command("type", {"text": text})
        )
        return gate.evaluate_sync(cmd, target_element=target_element)

    if tool_name == "press_keys":
        raw_keys = args.get("keys") or args.get("shortcut") or ""
        if isinstance(raw_keys, list):
            raw_keys = "+".join(str(k) for k in raw_keys)
        combo = parse_combo(str(raw_keys).replace(",", "+"))
        if combo:
            return gate.evaluate_sync(Command("press", {"keys": combo}), target_element=target_element)

    if tool_name == "computer_use":
        goal = str(args.get("goal") or "")
        if deny := contains_hard_deny_text(goal):
            return GateVerdict("deny", deny)

    if tool_name in ("click_element_by_id", "mouse_actions"):
        el_id = args.get("element_id")
        cmd = (
            Command("el_press", {"element": int(el_id)})
            if isinstance(el_id, int) and el_id >= 1
            else Command("click", {"x": int(args.get("x") or 0), "y": int(args.get("y") or 0)})
        )
        return gate.evaluate_sync(cmd, target_element=target_element)

    return GateVerdict("allow", "ok")


def build_computer_use_execution_decisions(
    tool_calls: list[dict[str, Any]],
    *,
    mode: ExecutionMode = "background",
) -> list[dict[str, Any]]:
    """Allow at most one actioning computer-use call per batch, blocking hard-deny payloads."""
    decisions: list[dict[str, Any]] = []
    action_call_seen = False

    for tool_call in tool_calls:
        function = tool_call.get("function", {}) if isinstance(tool_call, dict) else {}
        name = function.get("name", "")
        args = _parse_args(function.get("arguments", {}))
        is_action_call = _is_actioning_computer_use_call(name, args)

        if name in _TEXT_AND_KEY_COMPUTER_USE_TOOLS or is_action_call:
            verdict = evaluate_tool_call_safety(name, args, mode=mode)
            if verdict.decision == "deny":
                decisions.append(
                    {
                        "allow": False,
                        "reason": verdict.reason,
                        "legal_next_action": (
                            "Legal next action: choose a non-destructive UI/read action or ask the user directly for manual confirmation."
                        ),
                    }
                )
                continue
            if name == "type_text" and contains_line_break(str(args.get("text") or "")) and verdict.decision == "confirm":
                decisions.append(
                    {
                        "allow": False,
                        "reason": "requires_confirmation:multiline_typed_text_presses_return",
                        "legal_next_action": (
                            "Legal next action: strip trailing newlines and call type_text with single-line text first, "
                            "then send press_keys('return') as a separate step only if submission is intended."
                        ),
                    }
                )
                continue

        if is_action_call and action_call_seen:
            decisions.append(
                {
                    "allow": False,
                    "reason": "blocked_by_computer_use_single_action_rule",
                    "legal_next_action": (
                        "Legal next action: wait for the single executing screen action in this turn to return its post_state, "
                        "then issue the next atomic base_jump_act step on the following turn."
                    ),
                }
            )
            continue

        if is_action_call:
            action_call_seen = True
        decisions.append({"allow": True, "reason": "ok"})

    return decisions
