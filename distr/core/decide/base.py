"""Decider contract: bounded, typed judgments answered by a fast backend or offline heuristic.

Adapted from Freefall's `decide/base.py` (MIT).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol, Sequence, runtime_checkable


class MalformedDecision(ValueError):
    """Raised when a remote decision backend returns an invalid, empty, or out-of-range payload.

    Unlike a network timeout (which falls back to `LocalDecider`), `MalformedDecision`
    fails closed in the safety gate (`confirm` required).
    """


@dataclass(frozen=True)
class Question:
    name: str
    kind: Literal["predicate", "choice", "score"]
    instructions: str
    options: list[str] | None = None
    levels: int | None = None


@dataclass(frozen=True)
class Answer:
    name: str
    kind: str
    probability: float | None = None
    choice: str | None = None
    probabilities: dict[str, float] | None = None
    score: float | None = None
    latency_ms: float = 0.0
    backend: str = ""
    confidence: float | None = None


@runtime_checkable
class Decider(Protocol):
    name: str

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[bytes] = (),
        state: dict[str, Any] | None = None,
    ) -> list[Answer]: ...


def addressed_to_agent() -> Question:
    return Question(
        name="addressed_to_agent",
        kind="predicate",
        instructions=(
            "Is this transcript chunk a request or instruction addressed to the computer "
            "assistant (as opposed to background talk, a phone call, or talking to someone else)?"
        ),
    )


def target(options: list[str]) -> Question:
    return Question(
        name="target",
        kind="choice",
        instructions=(
            "The user referred to something on screen (for example 'this' or 'that'). "
            "Which candidate element do they most likely mean?"
        ),
        options=options,
    )


def step_done() -> Question:
    return Question(
        name="step_done",
        kind="predicate",
        instructions="Looking at the latest screenshot and state, has the expected effect happened?",
    )


def risk(levels: int = 5) -> Question:
    return Question(
        name="risk",
        kind="score",
        instructions=(
            "Is executing this computer action right now irreversible and high-risk? High "
            "only for: sending a message, email or post (pressing Send, or Return in a "
            "message box), deleting files or data, purchases and payments, entering a "
            "password or other credentials. Everything else is low, even when it changes "
            "something: opening, navigating, scrolling, typing into ordinary fields, "
            "editing a draft, saving, dragging, copying, pasting."
        ),
        levels=levels,
    )


def needs_replan() -> Question:
    return Question(
        name="needs_replan",
        kind="predicate",
        instructions=(
            "Given the latest screenshot and current plan, did the screen change in a way "
            "that makes remaining steps stale (e.g. unexpected modal, error, login wall, or different app)?"
        ),
    )
