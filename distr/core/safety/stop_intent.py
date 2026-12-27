"""Deterministic, zero-LLM (<1ms) lifecycle stop/pause/resume/status intent matcher.

Used across:
- Gemini Live & OpenAI/OpenRouter Realtime voice transcripts (``stop_command``)
- ``execution_router.route_request`` pre-LLM intercept when a Flight Plan is active
- ``FlightPlanManager`` voice/chat control commands

Designed for high recall on natural emergency/stop phrases ("stop doing what you're
doing", "stop watching", "cancel the flight plan", "stand down") and near-zero false
positives on ordinary instructions ("don't stop the server", "stop by the office").
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal, Optional

LifecycleKind = Literal["stop", "pause", "resume", "status"]

EXACT_STOP_PHRASES: frozenset[str] = frozenset(
    {
        "stop",
        "cancel",
        "halt",
        "abort",
        "never mind",
        "nevermind",
        "stand down",
        "enough",
        "stop it",
        "stop now",
        "stop that",
        "stop everything",
        "stop all",
        "cancel that",
        "cancel everything",
        "cancel all",
        "abort that",
        "abort mission",
        "abort flight plan",
        "stop watching",
        "stop autopilot",
        "stop basejump",
        "stop flight plan",
        "stop the flight plan",
        "kill the flight plan",
        "end the flight plan",
        "quit watching",
        "leave it",
        "hands off",
    }
)

EXACT_PAUSE_PHRASES: frozenset[str] = frozenset(
    {
        "pause",
        "hold on",
        "wait",
        "wait a second",
        "wait a moment",
        "hang on",
        "freeze",
        "pause that",
        "pause watching",
        "pause autopilot",
        "pause the flight plan",
        "pause flight plan",
        "hold everything",
    }
)

EXACT_RESUME_PHRASES: frozenset[str] = frozenset(
    {
        "resume",
        "carry on",
        "keep going",
        "continue",
        "go on",
        "resume watching",
        "resume autopilot",
        "resume the flight plan",
        "resume flight plan",
        "continue the flight plan",
        "continue watching",
        "unpause",
    }
)

EXACT_STATUS_PHRASES: frozenset[str] = frozenset(
    {
        "what are you doing",
        "what are you watching",
        "flight plan status",
        "autopilot status",
        "status of the flight plan",
        "what is running",
        "whats running",
        "what's running",
    }
)

# Guard against negated or unrelated phrases like "don't stop the server" or "stop by the store"
_NEGATION_PREFIX_RE = re.compile(
    r"^(?:please\s+)?(?:do\s+not|don't|dont|never)\s+",
    re.IGNORECASE,
)

# Natural-language stop patterns (matched after stripping polite prefixes/suffixes)
_STOP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^stop\s+doing\s+(?:what\s+you(?:'re|\s+are)\s+doing|that|this|everything)$", re.I),
    re.compile(r"^stop\s+(?:whatever\s+)?you(?:'re|\s+are)\s+doing$", re.I),
    re.compile(r"^(?:stop|cancel|abort|end|kill|terminate|shut\s+down)\s+(?:the\s+|this\s+|all\s+)?(?:flight\s+plans?|autopilot|basejump|watching|monitoring|automation|task|mission|agent|it|that|everything|now)$", re.I),
    re.compile(r"^(?:please\s+)?(?:stop|cancel|abort)\s+(?:right\s+)?now$", re.I),
    re.compile(r"^i\s+(?:said|want\s+you\s+to)\s+stop(?:\s+doing\s+(?:what\s+you(?:'re|\s+are)\s+doing|that))?$", re.I),
)

_PAUSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:pause|freeze|hold)\s+(?:the\s+|this\s+|all\s+)?(?:flight\s+plans?|autopilot|basejump|watching|monitoring|it|that|everything)(?:\s+for\s+a\s+(?:sec|second|moment|minute))?$", re.I),
)

_RESUME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:resume|continue|unpause)\s+(?:the\s+|this\s+)?(?:flight\s+plans?|autopilot|basejump|watching|monitoring|it|that)$", re.I),
)

_POLITE_PREFIX_RE = re.compile(
    r"^(?:hey\s+(?:decisions|hayley|basejump|computer|agent)[\s,]+|ok(?:ay)?[\s,]+|please[\s,]+|actually[\s,]+)+",
    re.IGNORECASE,
)
_POLITE_SUFFIX_RE = re.compile(
    r"(?:[\s,]+(?:please|right\s+now|immediately|for\s+me|thanks|thank\s+you))+$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LifecycleIntent:
    kind: LifecycleKind
    phrase: str
    normalized: str
    confidence: float = 1.0


def _normalize(text: str) -> str:
    cleaned = re.sub(r"[\u2018\u2019]", "'", str(text or "").strip())
    cleaned = re.sub(r"[.!?,;:]+$", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def match_stop_intent(text: str) -> Optional[LifecycleIntent]:
    """Classify ``text`` as a lifecycle control intent (``stop``, ``pause``, ``resume``, ``status``) or None."""
    raw = _normalize(text)
    if not raw or len(raw) > 120:
        return None
    if _NEGATION_PREFIX_RE.match(raw):
        return None

    core = _POLITE_PREFIX_RE.sub("", raw).strip()
    core = _POLITE_SUFFIX_RE.sub("", core).strip()
    if not core:
        return None
    low = core.lower()

    if low in EXACT_STOP_PHRASES:
        return LifecycleIntent(kind="stop", phrase=raw, normalized=low, confidence=1.0)
    if low in EXACT_PAUSE_PHRASES:
        return LifecycleIntent(kind="pause", phrase=raw, normalized=low, confidence=1.0)
    if low in EXACT_RESUME_PHRASES:
        return LifecycleIntent(kind="resume", phrase=raw, normalized=low, confidence=1.0)
    if low in EXACT_STATUS_PHRASES:
        return LifecycleIntent(kind="status", phrase=raw, normalized=low, confidence=1.0)

    for rx in _STOP_PATTERNS:
        if rx.match(core):
            return LifecycleIntent(kind="stop", phrase=raw, normalized=low, confidence=0.95)
    for rx in _PAUSE_PATTERNS:
        if rx.match(core):
            return LifecycleIntent(kind="pause", phrase=raw, normalized=low, confidence=0.95)
    for rx in _RESUME_PATTERNS:
        if rx.match(core):
            return LifecycleIntent(kind="resume", phrase=raw, normalized=low, confidence=0.95)

    return None


def is_stop_phrase(text: str) -> bool:
    """Return True when ``text`` is an explicit stop/pause emergency phrase for live sessions."""
    intent = match_stop_intent(text)
    return intent is not None and intent.kind in ("stop", "pause")


__all__ = [
    "EXACT_PAUSE_PHRASES",
    "EXACT_RESUME_PHRASES",
    "EXACT_STATUS_PHRASES",
    "EXACT_STOP_PHRASES",
    "LifecycleIntent",
    "LifecycleKind",
    "is_stop_phrase",
    "match_stop_intent",
]
