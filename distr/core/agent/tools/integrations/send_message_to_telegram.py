from typing import Any, Optional, Type
import logging
from pydantic import BaseModel, Field
from langchain.tools import BaseTool

logger = logging.getLogger(__name__)


class SendMessageToTelegramInput(BaseModel):
    message: str = Field(
        description=(
            "The exact text message to deliver to the user's phone on Telegram. "
            "Include the concrete answer, summary, link, number, or details the user asked to have texted or sent to their phone."
        )
    )


class SendMessageToTelegramTool(BaseTool):
    name: str = "send_message_to_telegram"
    description: str = (
        "Send a plain text message directly to the user's connected Telegram chat (their phone). "
        "Use this whenever the user asks to 'text me that', 'send that to my phone', 'message me that', "
        "'telegram me that', or 'ping me that'. Put the actual content to deliver in 'message'."
    )
    args_schema: Type[BaseModel] = SendMessageToTelegramInput

    event_queue: Optional[Any] = Field(default=None, exclude=True)

    def __init__(self, event_queue=None, **kwargs):
        super().__init__(**kwargs)
        self.event_queue = event_queue

    def _run(self, message: str, **kwargs) -> str:
        clean_message = str(message or "").strip()
        if not clean_message:
            return "Error sending Telegram message: message text is empty."

        try:
            event_queue = self.event_queue
            if event_queue is None:
                try:
                    from distr.core.signals import get_agent_event_queue

                    event_queue = get_agent_event_queue()
                    self.event_queue = event_queue
                except Exception:
                    event_queue = None
            if event_queue is None:
                return "Error sending Telegram message: Telegram delivery bridge is unavailable."

            from distr.core.actions.ipc_ack import new_ack_id, wait_for_ack

            ack_id = new_ack_id()
            event_queue.put(
                (
                    "send_to_telegram",
                    {
                        "text": clean_message,
                        "is_done": False,
                        "provider": "tool",
                        "explicit_notification_intent": True,
                        "engagement_kind": "direct_message",
                        "engagement_subject_type": "tool",
                        "engagement_subject_id": "send_message_to_telegram",
                        "ack_id": ack_id,
                    },
                ),
                block=False,
            )
            ack = wait_for_ack(ack_id, timeout_s=45.0)
            if not ack:
                return "Error sending Telegram message: Telegram delivery was not confirmed."
            if not ack.get("ok"):
                detail = str(ack.get("message") or "Telegram delivery failed.")
                return f"Error sending Telegram message: {detail}"
            message_id = str(ack.get("message_id") or "").strip()
            if not message_id:
                return "Error sending Telegram message: Telegram delivery ack had no message_id."
            return f"Message sent: {clean_message} (message_id={message_id})"
        except Exception as exc:
            logger.exception("Failed to enqueue Telegram text message")
            return f"Error sending Telegram message: {exc}"

    async def _arun(self, message: str, **kwargs) -> str:
        return self._run(message=message)
