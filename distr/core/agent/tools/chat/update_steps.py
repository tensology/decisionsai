"""Oracle tool: update_steps (live Antigravity-style task progress checklist).

Persists steps on the active chat via ``distr.core.turn_runtime.thread_steps``
and broadcasts ``thread_steps`` over WebSocket so both Oracle chats and
Development threads render the exact same live checklist card.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, List, Optional, Union

from langchain.tools import BaseTool
from pydantic import BaseModel, Field


class StepItemInput(BaseModel):
    title: str = Field(description="Short imperative step title (2 to 6 plain words).")
    status: str = Field(
        default="pending",
        description="Step status: pending, in_progress, done, skipped, or failed.",
    )
    id: Optional[str] = Field(default=None, description="Optional stable step id.")


class UpdateStepsInput(BaseModel):
    steps: List[Union[StepItemInput, dict[str, Any], str]] = Field(
        description=(
            "Full ordered list of 3 to 8 steps for the current multi-step task. "
            "Each call replaces the previous checklist."
        )
    )
    chat_id: Optional[int] = Field(
        default=None,
        description="Optional chat or thread id. Defaults to the active conversation.",
    )
    focus: Optional[str] = Field(
        default=None,
        description="Optional short live focus phrase shown beneath the checklist while working.",
    )


UPDATE_STEPS_DESCRIPTION = (
    "Create or update the live task progress checklist shown inline in the active chat or Development thread. "
    "Use immediately at the start of any multi-step request (3+ distinct steps) to break the work into 3 to 8 "
    "short imperative steps (2 to 6 plain words each), marking the current step 'in_progress' and the rest 'pending'. "
    "Always pass the full ordered list when advancing steps, and mark every finished step 'done' (or 'failed'/'skipped') "
    "before your final reply. Skip for quick 1-2 step questions, lookups, or writing/drafting prompts, tickets, "
    "or text to the clipboard. This tool ONLY updates the UI checklist and does NOT queue or start any background work: "
    "immediately call the actual action tools in the same turn and never stop with 'give me a second' or leave steps pending."
)


def _coerce_step_items(raw_steps: Any) -> list[Any]:
    items: list[Any] = []
    for item in raw_steps or []:
        if hasattr(item, "model_dump"):
            items.append(item.model_dump())
        elif hasattr(item, "dict"):
            items.append(item.dict())
        else:
            items.append(item)
    return items


class UpdateStepsTool(BaseTool):
    name: str = "update_steps"
    description: str = UPDATE_STEPS_DESCRIPTION
    args_schema: type[BaseModel] = UpdateStepsInput

    def __init__(self, chat_manager: Any = None, **kwargs: Any):
        super().__init__(**kwargs)
        object.__setattr__(self, "_chat_manager", chat_manager)

    def _resolve_chat_id(self, explicit_chat_id: Optional[int]) -> Optional[int]:
        if explicit_chat_id is not None:
            try:
                cid = int(explicit_chat_id)
                if cid > 0:
                    return cid
            except (TypeError, ValueError):
                pass
        manager = getattr(self, "_chat_manager", None)
        if manager is not None and hasattr(manager, "get_current_chat"):
            try:
                cid = manager.get_current_chat()
                if cid is not None and int(cid) > 0:
                    return int(cid)
            except Exception:
                pass
        return None

    def _run(
        self,
        steps: List[Union[StepItemInput, dict[str, Any], str]],
        chat_id: Optional[int] = None,
        focus: Optional[str] = None,
        **_: object,
    ) -> str:
        from distr.core.turn_runtime.thread_steps import (
            normalize_thread_steps,
            save_thread_steps,
        )

        coerced = _coerce_step_items(steps)
        target_chat_id = self._resolve_chat_id(chat_id)
        persisted = False
        if target_chat_id is not None:
            try:
                saved = save_thread_steps(int(target_chat_id), coerced, focus=focus, broadcast=True)
                persisted = True
            except LookupError:
                saved = normalize_thread_steps(coerced)
        else:
            saved = normalize_thread_steps(coerced)
        completed = sum(1 for item in saved if item.get("status") == "done")
        has_unfinished = any(item.get("status") in ("in_progress", "pending") for item in saved)
        payload: dict[str, Any] = {
            "ok": persisted,
            "persisted": persisted,
            "chat_id": target_chat_id,
            "steps": saved,
            "focus": str(focus or "").strip(),
            "completed": completed,
            "total": len(saved),
        }
        if has_unfinished:
            payload["note"] = (
                "Checklist updated only (no background job started). "
                "Continue calling the actual tools now to complete the pending steps in this turn."
            )
        return json.dumps(payload, ensure_ascii=False)

    async def _arun(
        self,
        steps: List[Union[StepItemInput, dict[str, Any], str]],
        chat_id: Optional[int] = None,
        focus: Optional[str] = None,
        **_: object,
    ) -> str:
        return await asyncio.to_thread(self._run, steps, chat_id, focus)
