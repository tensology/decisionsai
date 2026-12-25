"""DecisionsAI Harness Substrate (M1): wire external coding harnesses to the shared brain.

One protocol entry (MCP stdio server + shared skill root + hooks + manifest) gives Cursor,
Claude Code, Codex and Gemini CLI the DecisionsAI skills router, code graph, tiered policy
and tool telemetry without the DecisionsAI desktop app running in the foreground.
"""

from .install import HARNESSES, install_substrate, verify_substrate, substrate_status
from .hooks import decide_hook, handle_pre_tool_use
from .telemetry import substrate_telemetry_summary

__all__ = [
    "HARNESSES",
    "decide_hook",
    "handle_pre_tool_use",
    "install_substrate",
    "substrate_status",
    "substrate_telemetry_summary",
    "verify_substrate",
]
