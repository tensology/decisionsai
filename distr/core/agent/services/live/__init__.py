"""Real-time multimodal live desktop sessions (Gemini Live API + Go sidecar)."""

from distr.core.agent.services.live.gemini_live_desktop import (
    DESKTOP_LIVE_FUNCTION_DECLARATIONS,
    GeminiLiveDesktopSession,
    execute_live_desktop_tool,
)

__all__ = [
    "DESKTOP_LIVE_FUNCTION_DECLARATIONS",
    "GeminiLiveDesktopSession",
    "execute_live_desktop_tool",
]
