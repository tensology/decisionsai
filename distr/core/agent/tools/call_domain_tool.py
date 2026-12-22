"""
CallDomainTool - static KV-cache-friendly dispatcher for retrieved domain tools.

Keeps the top-level provider ``tools`` array byte-identical across turns (~13
frozen core tools) while allowing the model to invoke any domain tool surfaced
in the trailing ``<turn_context>`` schema hints or discovered via ``request_tool``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, Optional

from pydantic import BaseModel, Field

from distr.core.agent.tools.base import BaseActionTool

logger = logging.getLogger(__name__)


class CallDomainToolInput(BaseModel):
    tool_name: str = Field(
        default="",
        description=(
            "Exact name of the domain tool to invoke (for example 'google_workspace', "
            "'development_control', 'kanban_ticket', or 'file_operations')."
        ),
    )
    arguments: Dict[str, Any] = Field(
        default_factory=dict,
        description="JSON object of keyword arguments matching the target domain tool's parameters.",
    )


class CallDomainTool(BaseActionTool):
    """Invoke a domain tool surfaced in ``<turn_context>`` without mutating the frozen tool prefix."""

    args_schema: type[BaseModel] = CallDomainToolInput

    def __init__(
        self,
        dispatcher: Optional[Callable[[str, dict], Any]] = None,
        **kwargs,
    ):
        super().__init__(
            name="call_domain_tool",
            description=(
                "Invoke any domain-specific tool listed in <turn_context> (or unlocked via request_tool) "
                "by passing its exact tool_name and arguments object."
            ),
            **kwargs,
        )
        object.__setattr__(self, "_dispatcher", dispatcher)

    def normalize_tool_args(self, arguments: dict) -> dict:
        raw = dict(arguments or {})
        tool_name = str(
            raw.pop("tool_name", None)
            or raw.pop("name", None)
            or raw.pop("tool", None)
            or ""
        ).strip()
        inner = raw.pop("arguments", None)
        if inner is None:
            inner = raw.pop("args", None)
        if isinstance(inner, str):
            text = inner.strip()
            if text:
                try:
                    parsed = json.loads(text)
                    inner = parsed if isinstance(parsed, dict) else {"text": text}
                except ValueError:
                    inner = {"text": text}
            else:
                inner = {}
        elif isinstance(inner, dict):
            inner = dict(inner)
        else:
            inner = {}

        # Merge any extra top-level kwargs that the model flattened beside tool_name
        for k, v in raw.items():
            if k not in {"last_user_message", "is_telegram_request"} and k not in inner:
                inner[k] = v

        return {"tool_name": tool_name, "arguments": inner}

    def _run(self, tool_name: str = "", arguments: Optional[Dict[str, Any]] = None, **kwargs) -> str:
        target = str(tool_name or "").strip()
        if not target:
            return "Error: call_domain_tool requires a non-empty 'tool_name'."
        if self._dispatcher is not None:
            return str(self._dispatcher(target, dict(arguments or {})))
        return (
            f"Error: Domain tool dispatcher is not bound for '{target}'. "
            "Use request_tool or call a directly bound tool."
        )
