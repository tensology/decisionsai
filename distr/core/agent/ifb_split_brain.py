"""IFB Split-Brain Coordinator (Voice Cortex vs. Executive Cortex).

Separates fast, sub-second conversational presence (System 1 / Voice Cortex,
e.g. Hayley) from slower multi-step research, skill execution, and Development
workstreams (System 2 / Executive Cortex, e.g. Oracle and Atlas).

Like a live TV host with an IFB (Interruptible Foldback) earpiece:
  - The Voice Cortex stays live, warm, and interruptible (<1s).
  - The Executive Cortex works asynchronously on the Shared Blackboard and
    whispers verified facts back into the host's earpiece queue.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from distr.core.agent.flight_envelope import (
    FlightDecision,
    classify_flight_envelope,
    flight_envelope_prompt_directive,
)
from distr.core.agent.live_skill_linker import (
    LinkedSkill,
    format_linked_skills_block,
    link_skills_for_turn,
)
from distr.core.agent.shared_blackboard import (
    BlackboardEntry,
    SharedBlackboard,
    get_shared_blackboard,
)


@dataclass(frozen=True)
class SplitBrainPlan:
    """Complete pre-turn execution plan for the Voice + Executive cortex."""

    session_id: str
    flight: FlightDecision
    linked_skills: tuple[LinkedSkill, ...]
    whispers: tuple[BlackboardEntry, ...]
    blackboard_entry: BlackboardEntry | None
    immediate_bridge: str
    prompt_injection: str
    async_dispatched: bool = False


def plan_voice_turn(
    session_id: str | int,
    user_message: str,
    *,
    host_agent: str = "Hayley",
    is_voice: bool = True,
    max_skills: int = 2,
    browser_tabs: list[str] | None = None,
) -> SplitBrainPlan:
    """Compile a conversational turn across Flight Envelope, Skill Linker, and Blackboard."""
    board: SharedBlackboard = get_shared_blackboard(session_id)
    if browser_tabs is not None:
        board.update_browser_context(browser_tabs)
    board.set_goal(user_message)

    active_dev = bool(board.active_dev_jobs()) or board.dev_hysteresis_turns > 0
    warm = None
    if is_voice:
        from distr.core.agent.speculative_prefetch import get_speculative_prefetcher

        warm = get_speculative_prefetcher().consume_warm_context(session_id, user_message)

    if warm is not None and not active_dev:
        flight = warm.flight
        linked = warm.linked_skills[:max_skills]
    else:
        flight = classify_flight_envelope(
            user_message,
            is_voice=is_voice,
            active_dev_context=active_dev,
            dev_hysteresis_turns=board.dev_hysteresis_turns,
        )
        linked = tuple(link_skills_for_turn(user_message, max_skills=max_skills))
    if flight.flight_class != "class_d_development" and board.dev_hysteresis_turns > 0:
        board.dev_hysteresis_turns = max(0, board.dev_hysteresis_turns - 1)

    whispers = tuple(board.drain_whispers())

    dispatched_entry: BlackboardEntry | None = None
    immediate_bridge = ""
    async_dispatched = False

    if flight.flight_class == "class_c_specialist":
        specialist = flight.recommended_specialist or "Oracle"
        dispatched_entry = board.post_unknown(
            user_message,
            author=host_agent,
            target_agent=specialist,
            metadata={"skills": [s.name for s in linked]},
        )
        async_dispatched = True
        immediate_bridge = (
            f"I'm handing that deep lookup to {specialist} in the background so we don't freeze here. "
            "I'll jump in as soon as they report back."
        )
    elif flight.flight_class == "class_d_development":
        specialist = flight.recommended_specialist or "Atlas"
        dispatched_entry = board.post_dev_job(
            user_message,
            author=host_agent,
            target_agent=specialist,
            metadata={"skills": [s.name for s in linked]},
        )
        async_dispatched = True
        immediate_bridge = (
            f"That looks like real engineering work, so I'm routing it to {specialist} in Development "
            "instead of hacking scripts in chat. I'll keep you posted here."
        )

    sections: list[str] = [flight_envelope_prompt_directive(flight)]
    skills_block = format_linked_skills_block(linked)
    if skills_block:
        sections.append(skills_block)
    if whispers:
        whisper_lines = ["## IFB Earpiece Updates (from background specialists)"]
        for w in whispers:
            whisper_lines.append(f"- {w.author}: {w.content}")
        sections.append("\n".join(whisper_lines))
    bb_snapshot = board.render_for_prompt()
    if bb_snapshot:
        sections.append(f"## Shared Session Blackboard\n{bb_snapshot}")

    return SplitBrainPlan(
        session_id=str(session_id),
        flight=flight,
        linked_skills=linked,
        whispers=whispers,
        blackboard_entry=dispatched_entry,
        immediate_bridge=immediate_bridge,
        prompt_injection="\n\n".join(sections),
        async_dispatched=async_dispatched,
    )
