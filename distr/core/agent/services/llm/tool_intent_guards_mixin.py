"""Tool intent guard and rewrite mixin extracted from openai_compat.py."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)


class ToolIntentGuardsMixin:
    """Cross-domain tool intent guardrails and deterministic rewrites."""

    @staticmethod
    def _tool_intent_block_reason(
        func_name: str,
        last_user_message: str,
        *,
        tickets_verified: bool = False,
    ) -> str:
        """Reject a cross-domain mutation when the user's intent is deterministic."""
        try:
            from distr.core.agent_capabilities import tool_block_reason

            capability_block = tool_block_reason(func_name)
            if capability_block:
                return capability_block
        except Exception:
            logger.debug("Could not evaluate agent capability guard", exc_info=True)
        if not str(last_user_message or "").strip():
            return ""
        try:
            from distr.core.agent.tool_intents import (
                forced_tool_names_for_text,
                is_explicit_create_action_request,
                is_saved_action_run_or_list_request,
            )

            ticket_scope_required = "create_ticket" in forced_tool_names_for_text(
                last_user_message
            )
            explicit_tools = set(forced_tool_names_for_text(last_user_message))
            if func_name == "computer_use" and "computer_use" not in explicit_tools:
                return (
                    "Blocked unrequested computer use: autonomous desktop control requires "
                    "an explicit multi-step screen or desktop request."
                )
            if func_name == "build_tool" and "build_tool" not in explicit_tools:
                return (
                    "Blocked unrequested tool creation: building a reusable capability requires "
                    "an explicit user request to build or save a tool. Use an existing native tool."
                )
            if func_name == "system_info" and not re.search(
                r"\b(model|provider|system\s+info|runtime|version|what\s+are\s+you|who\s+are\s+you)\b",
                last_user_message,
                re.IGNORECASE,
            ):
                return (
                    "Blocked unrelated system information lookup: the user did not ask about "
                    "the model, provider, runtime, or system configuration."
                )
            if (
                func_name == "set_window_bounds"
                and "window_management" in explicit_tools
                and re.search(r"\b(screen|monitor|display)\b", last_user_message, re.IGNORECASE)
            ):
                return (
                    "Blocked raw display-index move: use window_management so numbered screens "
                    "are resolved dynamically from their live physical left-to-right order."
                )
            if func_name == "create_action" and ticket_scope_required:
                return (
                    "Blocked wrong-domain mutation: this request is about durable tickets. "
                    "Use create_ticket and require its returned ticket id; create_action creates "
                    "a desktop macro Action, not project work."
                )
            if (
                func_name == "create_action"
                and is_saved_action_run_or_list_request(last_user_message)
                and not is_explicit_create_action_request(last_user_message)
            ):
                return (
                    "Blocked wrong-domain mutation: this request is to run or list an "
                    "existing saved action. Use play_action."
                )
            if func_name == "pi_agent" and ticket_scope_required and not tickets_verified:
                return (
                    "Blocked premature worker dispatch: this request explicitly requires ticket "
                    "scoping first. Create and verify the durable board tickets, then dispatch "
                    "ready tickets through the linked workflow in a later tool round."
                )
        except Exception:
            logger.debug("Could not evaluate deterministic tool-intent guard", exc_info=True)
        return ""

    @staticmethod
    def _rewrite_tool_for_intent(func_name: str, func_args: dict, user_message: str):
        """Repair deterministic provider-status and named-email misroutes."""
        text = str(user_message or "")
        action = str((func_args or {}).get("action") or "").strip().lower()
        if func_name == "tensology_workspace" and action in {
            "calendar_create_event",
            "create_calendar_event",
            "calendar_create_events_batch",
            "create_calendar_events_batch",
        }:
            repaired_args = dict(func_args or {})
            repaired_args["action"] = (
                "create_calendar_events_batch"
                if "batch" in action or action.endswith("events")
                else "create_calendar_event"
            )
            return "google_workspace", repaired_args
        email_topic_match = re.search(
            r"\bemail\s+(?:about|from|regarding)\s+([^,.!?]+)", text, re.IGNORECASE
        )
        if (
            func_name == "google_workspace"
            and action in {"read_email", "get_email"}
            and email_topic_match
        ):
            topic = email_topic_match.group(1).strip()
            if topic:
                return "google_workspace", {
                    "action": "find_and_read_email",
                    "params": {"query": topic},
                }
        google_status = re.search(
            r"\b(google|gmail|google\s+calendar|google\s+drive|google\s+workspace)\b",
            text,
            re.IGNORECASE,
        ) and not re.search(
            r"\b(model|gemini|vertex|llm)\b", text, re.IGNORECASE
        ) and re.search(
            r"\b(connect(?:ed|ion)?|auth(?:enticated|entication)?|working|access|use|check|try)\b",
            text,
            re.IGNORECASE,
        )
        if func_name == "system_info" and google_status:
            return "google_workspace", {"action": "connection_status"}
        if func_name == "clipboard_action":
            try:
                from distr.core.agent.tools.clipboard.clipboard_actions import (
                    is_existing_clipboard_request,
                    is_selection_read_request,
                    is_selection_snippet_request,
                )
            except Exception:
                return func_name, func_args
            if action not in {"explain", "elaborate", "set", "write"}:
                repaired = dict(func_args or {})
                if is_existing_clipboard_request(text):
                    repaired["action"] = "read_clipboard"
                    repaired.setdefault("text", text)
                    return func_name, repaired
                if is_selection_snippet_request(text):
                    repaired["action"] = "snippet"
                    repaired["text"] = text
                    return func_name, repaired
                if is_selection_read_request(text):
                    repaired["action"] = "read"
                    repaired.setdefault("text", text)
                    return func_name, repaired
        return func_name, func_args
