"""Group discussion discernment and anti-loop guard for Telegram multi-agent chats.

Lets agents read and follow each other's messages in a group chat and chime in
when they have a genuine rebuttal, missing risk, or direct mention -- while
preventing endless agent-to-agent ping-pong loops and empty "I agree" chatter.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import re
import threading
import time
from typing import Callable, Optional

_REBUTTAL_RE = re.compile(
    r"\b(actually|however|disagree|wait\b|hold\s+on|correction|not\s+quite|missing|risk:|breaks|bug:|wrong|instead)\b",
    re.IGNORECASE,
)
_EMPTY_AGREEMENT_RE = re.compile(
    r"^(?:i\s+agree|agreed|sounds\s+good|great\s+point|makes\s+sense|noted|thanks|thank\s+you|cool|ok(?:ay)?|👍|✅)[\s.!]*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class GroupTurn:
    sender_id: str
    sender_name: str
    is_agent: bool
    text: str
    timestamp: float


@dataclass(frozen=True)
class DiscernmentDecision:
    should_respond: bool
    reason: str
    cooldown_remaining_s: float = 0.0


class GroupDiscernmentGuard:
    """Anti-loop and relevance gate for multi-agent Telegram group conversations."""

    def __init__(
        self,
        *,
        max_consecutive_agent_turns: int = 2,
        per_agent_cooldown_s: float = 45.0,
        history_size: int = 40,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_consecutive_agent_turns = max(1, int(max_consecutive_agent_turns))
        self.per_agent_cooldown_s = max(1.0, float(per_agent_cooldown_s))
        self._history_size = max(5, int(history_size))
        self._clock = clock
        self._lock = threading.Lock()
        self._history: dict[str, deque[GroupTurn]] = {}
        self._last_agent_reply: dict[tuple[str, str], float] = {}

    def record_turn(
        self,
        group_key: str,
        *,
        sender_id: str,
        sender_name: str,
        is_agent: bool,
        text: str,
    ) -> None:
        now = float(self._clock())
        key = str(group_key or "default")
        with self._lock:
            buf = self._history.setdefault(key, deque(maxlen=self._history_size))
            buf.append(
                GroupTurn(
                    sender_id=str(sender_id),
                    sender_name=str(sender_name),
                    is_agent=bool(is_agent),
                    text=str(text or ""),
                    timestamp=now,
                )
            )
            if is_agent:
                self._last_agent_reply[(key, str(sender_id))] = now

    def consecutive_agent_turns(self, group_key: str) -> int:
        key = str(group_key or "default")
        with self._lock:
            buf = self._history.get(key)
            if not buf:
                return 0
            count = 0
            for turn in reversed(buf):
                if turn.is_agent:
                    count += 1
                else:
                    break
            return count

    def should_agent_respond(
        self,
        group_key: str,
        *,
        agent_id: str,
        incoming_text: str,
        incoming_is_agent: bool,
        directly_mentioned: bool = False,
        proposed_reply: str = "",
    ) -> DiscernmentDecision:
        """Decide whether ``agent_id`` should speak in ``group_key`` without causing loops or chatter."""
        key = str(group_key or "default")
        now = float(self._clock())

        # 1. Suppress empty "I agree" / "Sounds good" filler replies
        if proposed_reply and _EMPTY_AGREEMENT_RE.match(proposed_reply.strip()):
            return DiscernmentDecision(False, "suppressed_low_value_agreement")

        # 2. Direct human mention always wins
        if directly_mentioned and not incoming_is_agent:
            return DiscernmentDecision(True, "human_direct_mention")

        # 3. Hard anti-loop breaker: cap consecutive agent-to-agent turns with no human in between
        consec = self.consecutive_agent_turns(key)
        if incoming_is_agent and consec >= self.max_consecutive_agent_turns:
            return DiscernmentDecision(False, f"max_consecutive_agent_turns_reached:{consec}")

        # 4. Per-agent cooldown against replying repeatedly to other agents
        if incoming_is_agent:
            with self._lock:
                last_t = self._last_agent_reply.get((key, str(agent_id)))
            if last_t is not None:
                rem = self.per_agent_cooldown_s - (now - last_t)
                if rem > 0 and not directly_mentioned:
                    return DiscernmentDecision(False, "agent_cooldown_active", cooldown_remaining_s=round(rem, 1))

            # Only respond to another agent if directly mentioned OR raising a substantive rebuttal
            has_rebuttal = bool(
                (proposed_reply and _REBUTTAL_RE.search(proposed_reply))
                or (incoming_text and "?" in incoming_text and directly_mentioned)
            )
            if directly_mentioned or has_rebuttal:
                return DiscernmentDecision(True, "substantive_agent_rebuttal" if has_rebuttal else "agent_direct_mention")
            return DiscernmentDecision(False, "no_rebuttal_or_mention_stay_silent")

        # 5. Human message in group (not directly mentioning a specific agent)
        return DiscernmentDecision(True, "human_message")


telegram_group_discernment = GroupDiscernmentGuard()

__all__ = [
    "DiscernmentDecision",
    "GroupDiscernmentGuard",
    "GroupTurn",
    "telegram_group_discernment",
]
