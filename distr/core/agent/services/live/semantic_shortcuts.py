"""Deterministic local Semantic Shortcut Router for Basejump Live (<40ms, $0).

Intercepts:
1. Voice Rewind / Undo ("undo", "undo that", "go back", "rewind") -> pops the latest
   deterministic inverse step from `ActionRewindStack`.
2. Compiled Muscle-Memory Routines -> matches a saved `DesktopRoutine` in `RoutineStore`
   for <50ms SafetyGate-checked replay without waking the cloud LLM.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Optional

from distr.core.agent.services.live.scene_graph import ActionRewindStack
from distr.core.desktop_routines import DesktopRoutine, RoutineStore

_REWIND_RE = re.compile(
    r"^(?:(?:please|ok|okay|hey|wait|actually|just)\s+)*"
    r"(?:undo(?:\s+that|\s+last)?|rewind(?:\s+that)?|revert(?:\s+that)?|take\s+that\s+back)"
    r"[\.\!\?\s]*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SemanticShortcutMatch:
    kind: str  # "rewind" | "routine"
    caption: str
    inverse_step: Optional[dict[str, Any]] = None
    routine: Optional[DesktopRoutine] = None


def match_semantic_shortcut(
    utterance: str,
    *,
    rewind_stack: Optional[ActionRewindStack] = None,
    routine_store: Optional[RoutineStore] = None,
    fg_app: str = "",
) -> Optional[SemanticShortcutMatch]:
    """Match a spoken utterance to a zero-cloud local shortcut (rewind or compiled routine)."""
    text = " ".join(str(utterance or "").split())
    if not text:
        return None

    # 1. Voice Rewind / Undo
    if rewind_stack is not None and _REWIND_RE.match(text):
        entry = rewind_stack.pop()
        if entry is not None and isinstance(entry.inverse_step, dict):
            return SemanticShortcutMatch(
                kind="rewind",
                caption=f"Rewound: {entry.target_label or entry.tool_name}",
                inverse_step=dict(entry.inverse_step),
            )

    # 2. Compiled Muscle-Memory Routine
    if routine_store is not None:
        routine = routine_store.match(text, app=fg_app)
        if routine is not None:
            return SemanticShortcutMatch(
                kind="routine",
                caption=f"Replaying routine: {routine.name}",
                routine=routine,
            )

    return None
