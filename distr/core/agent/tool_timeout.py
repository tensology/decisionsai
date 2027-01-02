"""Wall-clock ceilings for blocking tool execution.

ProgressWatch already tracks whole-turn hard ceilings (30 minutes by default).
That is too coarse for a wedged ``execute_code`` scan: on 1 Jan a recursive
filesystem walk hung ~16 minutes with no reply. Every provider path should
apply the same per-tool timeout used by the OpenAI-compatible runner.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

DEFAULT_TOOL_TIMEOUT_S = 90.0


def timeout_seconds_for_tool(owner: Any, func_name: str, func_args: dict | None = None) -> float:
    """Reuse the OpenAI-compatible timeout table when the owner exposes it."""
    resolver = getattr(owner, "_tool_execution_timeout_seconds", None)
    if callable(resolver):
        try:
            return float(resolver(func_name, func_args or {}))
        except Exception:
            pass
    long_running = getattr(owner, "_LONG_RUNNING_TOOL_TIMEOUTS", None) or {}
    if func_name in long_running:
        return float(long_running[func_name])
    default = getattr(owner, "_TOOL_EXECUTION_TIMEOUT_SEC", DEFAULT_TOOL_TIMEOUT_S)
    try:
        return float(default)
    except (TypeError, ValueError):
        return DEFAULT_TOOL_TIMEOUT_S


async def await_blocking_tool(
    function: Callable[[], Any],
    *,
    timeout_seconds: float,
    tool_name: str,
) -> Any:
    """Run ``function`` in the default executor and enforce a wall-clock timeout."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, function),
            timeout=float(timeout_seconds),
        )
    except asyncio.TimeoutError as exc:
        raise TimeoutError(
            f"Tool '{tool_name}' timed out after {float(timeout_seconds):.0f} seconds"
        ) from exc
