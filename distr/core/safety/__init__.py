"""Computer-use safety gate, streaming command grammar, execution modes, and killswitch."""

from __future__ import annotations

from .commands import (
    EXECUTION_MODES,
    GUIDE_VERBS,
    MUTATING_VERBS,
    Command,
    ExecutionMode,
    LineParser,
    RejectedCommand,
    moves_focus,
    parse_command_line,
)
from .computer_gate import GateVerdict, SafetyGate, contains_hard_deny_text, contains_line_break
from .killswitch import EscTwiceKillSwitch, HeldInputState
from .stop_intent import LifecycleIntent, is_stop_phrase, match_stop_intent

__all__ = [
    "Command",
    "EXECUTION_MODES",
    "EscTwiceKillSwitch",
    "ExecutionMode",
    "GUIDE_VERBS",
    "GateVerdict",
    "HeldInputState",
    "LifecycleIntent",
    "LineParser",
    "MUTATING_VERBS",
    "RejectedCommand",
    "SafetyGate",
    "contains_hard_deny_text",
    "contains_line_break",
    "is_stop_phrase",
    "match_stop_intent",
    "moves_focus",
    "parse_command_line",
]
