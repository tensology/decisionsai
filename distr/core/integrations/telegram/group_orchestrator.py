"""Phase 5: Multi-Agent Executive Group Runtime backed by GroupDiscernmentGuard.

Selects at most 1-2 relevant specialist seats for a human message in a Telegram
group/topic, and enforces ``GroupDiscernmentGuard`` (rebuttal-only, 2-turn hard
loop breaker, 45s cooldown, empty-agreement suppression) on all agent follow-ups.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Optional, Sequence

from distr.core.integrations.telegram.group_discernment import (
    DiscernmentDecision,
    GroupDiscernmentGuard,
    telegram_group_discernment,
)


@dataclass(frozen=True)
class SeatSpec:
    agent_id: str
    display_name: str
    keywords: tuple[str, ...] = field(default_factory=tuple)

    def is_mentioned(self, text: str) -> bool:
        low = (text or "").lower()
        return f"@{self.agent_id.lower()}" in low or f"@{self.display_name.lower()}" in low or (
            self.display_name.lower() in low and len(self.display_name) >= 3
        )

    def relevance_score(self, text: str) -> int:
        low = (text or "").lower()
        score = 10 if self.is_mentioned(low) else 0
        for kw in self.keywords:
            if kw.lower() in low:
                score += 2
        return score


class GroupOrchestrator:
    """Routes multi-seat Telegram group discussions cleanly without bot ping-pong loops."""

    def __init__(
        self,
        *,
        guard: Optional[GroupDiscernmentGuard] = None,
        max_seats_per_human_turn: int = 2,
    ) -> None:
        self.guard = guard if guard is not None else telegram_group_discernment
        self.max_seats_per_human_turn = max(1, int(max_seats_per_human_turn))

    def select_responding_seats(
        self,
        group_key: str,
        *,
        incoming_text: str,
        sender_id: str,
        sender_name: str,
        incoming_is_agent: bool,
        seats: Sequence[SeatSpec],
        proposed_replies: Optional[Mapping[str, str]] = None,
    ) -> list[tuple[SeatSpec, DiscernmentDecision]]:
        """Record the incoming turn and return the ordered list of seats permitted to respond."""
        self.guard.record_turn(
            group_key,
            sender_id=sender_id,
            sender_name=sender_name,
            is_agent=incoming_is_agent,
            text=incoming_text,
        )

        replies = proposed_replies or {}
        scored: list[tuple[int, SeatSpec, DiscernmentDecision]] = []
        for seat in seats:
            if seat.agent_id == sender_id:
                continue
            mentioned = seat.is_mentioned(incoming_text)
            rel = seat.relevance_score(incoming_text)
            decision = self.guard.should_agent_respond(
                group_key,
                agent_id=seat.agent_id,
                incoming_text=incoming_text,
                incoming_is_agent=incoming_is_agent,
                directly_mentioned=mentioned,
                proposed_reply=str(replies.get(seat.agent_id) or ""),
            )
            if not decision.should_respond:
                continue
            # For human messages with no direct mention, require at least one specialty match unless only 1 seat exists
            if not incoming_is_agent and not mentioned and rel == 0 and len(seats) > 1:
                continue
            scored.append((rel, seat, decision))

        scored.sort(key=lambda item: item[0], reverse=True)
        limit = 1 if incoming_is_agent else self.max_seats_per_human_turn
        return [(seat, dec) for _rel, seat, dec in scored[:limit]]


group_orchestrator = GroupOrchestrator()

__all__ = ["GroupOrchestrator", "SeatSpec", "group_orchestrator"]
