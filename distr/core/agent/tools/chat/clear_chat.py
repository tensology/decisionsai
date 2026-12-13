from distr.core.agent.tools.base import BaseActionTool
from pydantic import BaseModel, Field
import logging

logger = logging.getLogger(__name__)


class ClearChatInput(BaseModel):
    confirm: bool = Field(
        default=True,
        description="Explicit confirmation to clear the chat (must be true to wipe history).",
    )


class ClearChatTool(BaseActionTool):
    """Tool for clearing the current chat history."""

    args_schema: type[BaseModel] = ClearChatInput

    def __init__(self, chat_manager=None):
        super().__init__(
            name="clear_agent_conversation",  # Explicitly set name to clear_chat (not "clear chat")
            description="Clears the active agent's conversation history. Use this tool when the user says 'clear chat', 'clear history', 'start over', 'reset conversation', or 'clear this chat'. This removes all messages from the conversation and keeps the agent. Call this tool directly - do not output JSON text.",
            action_config={
                "trigger": "clear chat",
                "description": "Clears the active agent's conversation history. Use this tool when the user says 'clear chat', 'clear history', 'start over', 'reset conversation', or 'clear this chat'. This removes all messages from the conversation and keeps the agent. Call this tool directly - do not output JSON text.",
                "method": "agents.clear_agent_conversation",
                "name": "clear_agent_conversation",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "confirm": {
                            "type": "boolean",
                            "description": "Explicit confirmation to clear the chat (default: true)"
                        }
                    }
                }
            },
            chat_manager=chat_manager
        )

    def _run(self, confirm: bool = True, **kwargs) -> str:
        """Execute the clear chat action."""
        logger.debug(f"Executing ClearChatTool (confirm={confirm})")

        if not confirm:
            return "Cancelled: confirm=false, so conversation history was not cleared."

        if not self._chat_manager:
            logger.error("Chat manager not available for ClearChatTool")
            return "Error: Agent conversation manager unavailable."

        try:
            current_chat_id = self._chat_manager.get_current_chat()
            if not current_chat_id:
                return "Error: No active agent conversation to clear."

            success = self._chat_manager.clear_chat_messages(current_chat_id)

            if success:
                return "Conversation history cleared. Starting fresh."
            else:
                return "Error: Failed to clear chat history."

        except Exception as e:
            logger.error(f"Error executing ClearChatTool: {e}", exc_info=True)
            return f"Error clearing chat: {str(e)}"

    async def _arun(self, confirm: bool = True, **kwargs) -> str:
        """Async wrapper delegating to sync _run."""
        return self._run(confirm=confirm, **kwargs)

