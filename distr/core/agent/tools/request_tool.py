"""
RequestToolTool — meta-tool that lets the LLM request a tool not currently
in its active tool set.

The tool accepts a query (exact tool name or natural-language description)
and delegates to an injection callback set by the session layer.  The
callback performs fuzzy matching against the full TOOL_REGISTRY and, on a
match, injects the cached tool instance into the session's active set.
"""

import logging
from typing import Callable, Optional, Tuple, Union

from pydantic import BaseModel, Field

from distr.core.agent.tools.base import BaseActionTool, coerce_transcription

# (success, message) or (success, message, injection_performed)
RequestToolCallbackResult = Union[Tuple[bool, str], Tuple[bool, str, bool]]

logger = logging.getLogger(__name__)


# The shared action schema called ``text`` "the full user request" and offered a ``transcription``
# list, so models put the query in ``transcription``, as a string, and validation failed.
class RequestToolInput(BaseModel):

    text: str = Field(
        default="",
        description="Exact name of the tool you need, or a short description of the capability (not the user's whole message).",
    )


class RequestToolTool(BaseActionTool):
    """Request a tool that is not currently available in the active tool set."""

    args_schema: type[BaseModel] = RequestToolInput

    def normalize_tool_args(self, arguments: dict) -> dict:
        """Accept the query in ``transcription``, ``tool_name``, ``name``, or ``query`` when ``text`` is empty."""
        normalized = dict(arguments or {})
        trans = coerce_transcription(normalized.pop("transcription", None))
        alt_query = (
            normalized.pop("tool_name", None)
            or normalized.pop("name", None)
            or normalized.pop("query", None)
        )
        if not str(normalized.get("text") or "").strip():
            if trans:
                normalized["text"] = " ".join(str(t) for t in trans).strip()
            elif alt_query:
                normalized["text"] = str(alt_query).strip()
        if not isinstance(normalized.get("text"), str):
            normalized["text"] = str(normalized.get("text") or "")
        return normalized

    def __init__(
        self,
        on_tool_requested: Optional[Callable[[str], RequestToolCallbackResult]] = None,
        **kwargs,
    ):
        super().__init__(
            name="request_tool",
            description=(
                "Request a tool that is not currently available in your active tool set. "
                "Use this when you need a capability you don't have access to right now. "
                "Provide either the exact tool name or a description of what you need."
            ),
            **kwargs,
        )
        object.__setattr__(self, "_on_tool_requested", on_tool_requested)

    # ------------------------------------------------------------------
    # Core execution
    # ------------------------------------------------------------------

    def _run(self, text: str = "", transcription: list = None, **kwargs) -> str:
        """Handle a tool-request query from the LLM.

        *text* is the query string — either an exact tool name or a
        natural-language description of the needed capability.
        """
        if self._on_tool_requested is None:
            logger.warning("RequestToolTool: injection callback not configured")
            return "Tool injection is not available in this session."

        raw = self._on_tool_requested(text or "")
        if len(raw) == 3:
            success, message, injection_performed = raw
        elif len(raw) == 2:
            success, message = raw
            # Legacy 2-tuple callbacks: assume injection when successful
            injection_performed = bool(success)
        else:
            logger.error(
                "RequestToolTool: callback returned tuple of length %d (expected 2 or 3)",
                len(raw),
            )
            return (
                "Internal error: invalid tool-request handler result "
                "(see application logs)."
            )

        if success and injection_performed:
            logger.info("RequestToolTool: injected tool for query %r", text)
        elif success:
            logger.info(
                "RequestToolTool: requested tool already active for query %r",
                text,
            )

        return message

    async def _arun(self, text: str = "", transcription: list = None, **kwargs) -> str:
        """Async variant — delegates to synchronous ``_run``."""
        return self._run(text=text, transcription=transcription, **kwargs)
