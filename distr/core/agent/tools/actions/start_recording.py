"""
Start Recording Tool for LangChain.

This tool starts recording an action (mouse and keyboard events).
"""

import logging
from typing import Any, Optional
from langchain.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.actions.naming import (
    extract_recording_title,
    generate_trigger_words,
    get_next_title,
    number_to_word,
    word_to_number,
)

logger = logging.getLogger(__name__)


class StartRecordingInput(BaseModel):
    """Input schema for start_recording tool."""
    text: Optional[str] = Field(
        default="",
        description="The full user request text (optional, used to extract an inline action title)",
    )
    title: Optional[str] = Field(
        default="",
        description="Optional name for the action being recorded (skips the post-stop naming prompt)",
    )


class StartRecordingTool(BaseTool):
    """
    Tool for starting action recording.

    Delegates lifecycle ownership to ActionRecorderHost in the main process.
    """

    name: str = "start_recording"
    description: str = """Start recording an action (mouse and keyboard events).

    Usage:
    - "start recording" -> Creates a new action with auto-incremented name and starts recording
    - "start recording action" -> Same as above
    - "start recording action [name]" -> Creates a named action and starts recording (skips naming prompt on stop)

    Click the tray icon, press Escape, or say "stop recording" when done.
    """
    args_schema: type[BaseModel] = StartRecordingInput
    event_queue: Any = Field(default=None, exclude=True)

    def __init__(self, event_queue=None, **data):
        super().__init__(**data)
        if event_queue:
            self.event_queue = event_queue

    def get_triggers(self) -> list[str]:
        """Get triggers for start recording."""
        return [
            "start recording", "begin recording", "record action",
            "record an action", "start recording action", "begin recording action",
        ]

    def _run(self, text: str = "", title: str = "", **kwargs) -> str:
        """Execute start recording."""
        try:
            if not self.event_queue:
                logger.warning("[START_RECORDING] No event_queue available - cannot start recording from agent process")
                return "Error: Cannot start recording (no event queue)"

            resolved_title = (title or "").strip() or extract_recording_title(text) or ""
            from distr.core.actions.ipc_ack import new_ack_id, wait_for_ack
            ack_id = new_ack_id()
            payload: dict[str, Any] = {"ack_id": ack_id}
            if resolved_title:
                payload["title"] = resolved_title

            logger.info("[START_RECORDING] Sending start_action_recording event (title=%r)", resolved_title or None)
            try:
                self.event_queue.put(("start_action_recording", payload))
            except Exception as e:
                logger.error(f"[START_RECORDING] Failed to emit event: {e}", exc_info=True)
                return f"Error starting recording: {str(e)}"

            ack = wait_for_ack(ack_id, timeout_s=0.35)
            if ack is not None:
                if not ack.get("ok"):
                    return f"Error: {ack.get('message') or 'Could not start recording.'}"
                if ack.get("message"):
                    return str(ack["message"])

            if resolved_title:
                return f"Starting recording for '{resolved_title}'. Say 'stop recording' or press Escape when done."
            return "Starting recording. Say 'stop recording' or press Escape when done."

        except Exception as e:
            logger.error(f"Error starting recording: {e}", exc_info=True)
            return f"Error starting recording: {str(e)}"

    async def _arun(self, text: str = "", title: str = "", **kwargs) -> str:
        return self._run(text=text, title=title)
