"""First-class Chat tool for the configured autonomous computer-use loop."""

from __future__ import annotations

from typing import Any, Optional

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field


class ComputerUseInput(BaseModel):
    goal: str = Field(description="The complete visible desktop goal to accomplish")
    max_iterations: int = Field(default=25, ge=1, le=50)
    stuck_threshold: int = Field(default=3, ge=1, le=10)
    escalate_on_ambiguity: bool = Field(default=True)
    screenshot_resize_width: int = Field(default=1280, ge=320, le=4096)


class ComputerUseTool(BaseTool):
    name: str = "computer_use"
    description: str = (
        "Autonomously complete a multi-step desktop task across any app: move/focus/snap windows, "
        "open apps, click/double-click/right-click/drag, type into documents, scrub timelines, "
        "batch micro-actions for speed, and draw live screen annotations. Prefer this for any goal "
        "with more than one GUI step (including non-project apps like Gmail, CapCut, Excalidraw, "
        "Illustrator, Finder, or browsers). Supports live mid-run voice steering."
    )
    args_schema: type[BaseModel] = ComputerUseInput

    def __init__(self, chat_manager: Any = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        object.__setattr__(self, "_chat_manager", chat_manager)

    def _run(
        self,
        goal: str,
        max_iterations: int = 25,
        stuck_threshold: int = 3,
        escalate_on_ambiguity: bool = True,
        screenshot_resize_width: int = 1280,
        **kwargs: Any,
    ) -> str:
        from distr.core.workflow.dispatcher import StepDispatcher

        config = {
            "goal": goal,
            "max_iterations": max_iterations,
            "stuck_threshold": stuck_threshold,
            "escalate_on_ambiguity": escalate_on_ambiguity,
            "screenshot_resize_width": screenshot_resize_width,
        }
        try:
            chat_id = self._chat_manager.get_current_chat() if self._chat_manager else None
            if chat_id is not None:
                config["_chat_id"] = int(chat_id)
                from distr.core.chat_turns import latest_active_turn_id

                turn_id = latest_active_turn_id(int(chat_id))
                if turn_id is not None:
                    config["_turn_id"] = int(turn_id)
        except Exception:
            pass
        result = StepDispatcher()._run_computer_use(
            {"id": 0, "instruction": goal, "action_type": "computer_use"},
            config,
            run_id=None,
        )
        output = str(result.get("output") or "")
        return output if result.get("passed") else f"Error: {output or 'Computer use did not complete the goal.'}"

    async def _arun(self, **kwargs: Any) -> str:
        return self._run(**kwargs)
