"""4-Class Flight Envelope, Sterile Cockpit Policy, and Utility Action Scorer.

Classifies every conversational turn *before* tools are mounted so a voice-first
agent never freezes for minutes running ad-hoc scripts when it should answer,
clarify, delegate to a specialist, or hand off cleanly to Development.

Flight classes:
  - ``class_a_chat``        (<3s):  Pure conversation, memory recall, clarification.
                                    Sterile cockpit strips ``execute_code`` / ``build_tool``.
  - ``class_b_tactical``    (<12s): Bounded 1-2 call deterministic lookup/action
                                    (calendar, email, browser tab, clipboard, open).
                                    Sterile cockpit strips ``execute_code`` unless
                                    the user explicitly asks to run code/scripts.
  - ``class_c_specialist``  (async): Deep multi-source research or investigation.
                                    Dispatches to specialist (e.g. Oracle / Nova)
                                    on the shared blackboard while voice stays live.
  - ``class_d_development`` (async): Repo code edits, multi-file debugging, builds,
                                    or tests. Promotes to a Development workstream
                                    instead of inline chat scripting, with hysteresis
                                    so multi-turn engineering chats stay latched.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from typing import Iterable, Literal, Sequence

FlightClass = Literal[
    "class_a_chat",
    "class_b_tactical",
    "class_c_specialist",
    "class_d_development",
]

STERILE_STRIPPED_TOOLS: frozenset[str] = frozenset({
    "execute_code",
    "build_tool",
})

_EXPLICIT_CODE_EXEC_RE = re.compile(
    r"\b("
    r"run\s+(?:a\s+|this\s+|the\s+)?(?:python|script|code|snippet|command|shell|bash)|"
    r"execute\s+(?:code|script|python)|"
    r"calculate\s+with\s+python|"
    r"python\s+one-?liner"
    r")\b",
    re.IGNORECASE,
)

_DEV_WORK_RE = re.compile(
    r"\b("
    r"fix\s+(?:the\s+|this\s+)?(?:bug|error|crash|regression|issue|test|build|sidebar|ui|api|endpoint)|"
    r"implement|refactor|migrate|add\s+(?:a\s+)?(?:feature|endpoint|component|migration|test|guard)|"
    r"debug\s+(?:the\s+|this\s+)?(?:code|repo|app|service|backend|frontend|failure)|"
    r"edit\s+(?:the\s+)?(?:file|code|repo|template|css|js|python)|"
    r"run\s+(?:pytest|tests|the\s+test\s+suite|lint|build|ci)|"
    r"open\s+a\s+pr|create\s+a\s+(?:pr|pull\s+request)|commit\s+and\s+push|"
    r"send\s+(?:this|that|it)\s+to\s+development|development\s+thread"
    r")\b",
    re.IGNORECASE,
)

_SPECIALIST_RESEARCH_RE = re.compile(
    r"\b("
    r"deep\s+dive|research\s+(?:this|the|what|how|competitors|market|options)|"
    r"compare\s+.{0,40}\s+(?:vs|versus|against|and)|"
    r"audit\s+(?:the\s+|my\s+)?(?:seo|codebase|architecture|site|repo|harness)|"
    r"(?:seo|security|codebase|architecture)\s+audit|"
    r"investigate\s+why|find\s+out\s+what\s+people\s+say|last\s+30\s+days|"
    r"scrape|crawl|benchmark|literature\s+review"
    r")\b",
    re.IGNORECASE,
)

_TACTICAL_LOOKUP_RE = re.compile(
    r"\b("
    r"check\s+(?:my\s+)?(?:calendar|email|emails|gmail|inbox|schedule|meetings|clipboard|browser|tab|tabs|notifications|weather|time)|"
    r"read\s+(?:my\s+)?(?:clipboard|email|emails|latest\s+message|open\s+tab|screen)|"
    r"open\s+(?:the\s+)?(?:app|browser|url|folder|file|board|ticket|calendar|gmail)|"
    r"send\s+(?:an?\s+)?(?:email|whatsapp|message|reply)|"
    r"create\s+(?:a\s+|an\s+)?(?:calendar\s+event|meeting|reminder|ticket|note)|"
    r"what(?:'s|\s+is)\s+(?:on\s+my\s+calendar|in\s+my\s+inbox|on\s+my\s+screen|in\s+my\s+clipboard|open\s+in\s+my\s+browser)"
    r")\b",
    re.IGNORECASE,
)

_CHAT_DEESCALATE_RE = re.compile(
    r"\b(never\s+mind|forget\s+coding|just\s+chat|back\s+to\s+chat|stop\s+dev|exit\s+dev)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class UtilityCandidate:
    """One scored candidate action from the Utility AI layer."""

    action: str
    flight_class: FlightClass
    confidence: float
    expected_info_gain: float
    latency_sec: float
    risk: float
    utility: float
    reason: str


@dataclass(frozen=True)
class FlightDecision:
    """Routing decision for a single conversational turn."""

    flight_class: FlightClass
    sla_seconds: float
    max_inline_tool_calls: int
    sterile_cockpit: bool
    allow_execute_code: bool
    recommended_specialist: str | None
    handoff_to_development: bool
    reason: str
    latched_by_hysteresis: bool = False
    candidates: tuple[UtilityCandidate, ...] = field(default_factory=tuple)


def is_sterile_cockpit_enabled() -> bool:
    """Global kill-switch for Sterile Cockpit (default enabled)."""
    raw = str(os.environ.get("DECISIONS_STERILE_COCKPIT_ENABLED", "true")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _score_utility(
    *,
    confidence: float,
    expected_info_gain: float,
    latency_sec: float,
    risk: float,
    interrupt_cost: float = 1.0,
) -> float:
    denom = max(0.25, latency_sec * max(0.25, risk) * max(0.5, interrupt_cost))
    return round((max(0.05, confidence) * max(0.1, expected_info_gain)) / denom, 4)


def classify_flight_envelope(
    text: str,
    *,
    is_voice: bool = False,
    active_dev_context: bool = False,
    dev_hysteresis_turns: int = 0,
) -> FlightDecision:
    """Classify ``text`` into one of the 4 Flight Envelope classes.

    Includes control-theory hysteresis: when ``active_dev_context`` is True (or
    ``dev_hysteresis_turns > 0``) and the user has not explicitly de-escalated,
    engineering follow-ups stay cleanly latched in ``class_d_development`` rather
    than oscillating between chat scripting and Development.
    """
    raw = (text or "").strip()
    if not raw:
        return FlightDecision(
            flight_class="class_a_chat",
            sla_seconds=3.0,
            max_inline_tool_calls=0,
            sterile_cockpit=is_sterile_cockpit_enabled(),
            allow_execute_code=False,
            recommended_specialist=None,
            handoff_to_development=False,
            reason="empty_utterance",
        )

    explicit_code = bool(_EXPLICIT_CODE_EXEC_RE.search(raw))
    dev_match = bool(_DEV_WORK_RE.search(raw))
    specialist_match = bool(_SPECIALIST_RESEARCH_RE.search(raw))
    tactical_match = bool(_TACTICAL_LOOKUP_RE.search(raw))
    deescalate = bool(_CHAT_DEESCALATE_RE.search(raw))

    # Control-theory hysteresis for active Development sessions
    latched_dev = (
        not deescalate
        and not tactical_match
        and (active_dev_context or dev_hysteresis_turns > 0)
        and (dev_match or len(raw.split()) >= 5)
        and not raw.endswith("?")
    )

    voice_interrupt_mult = 1.6 if is_voice else 1.0
    candidates: list[UtilityCandidate] = [
        UtilityCandidate(
            action="direct_chat_or_clarify",
            flight_class="class_a_chat",
            confidence=0.85 if not (dev_match or specialist_match or tactical_match) else 0.35,
            expected_info_gain=0.85,
            latency_sec=1.5,
            risk=0.25,
            utility=_score_utility(
                confidence=0.85 if not (dev_match or specialist_match or tactical_match) else 0.35,
                expected_info_gain=0.85,
                latency_sec=1.5,
                risk=0.25,
                interrupt_cost=1.0,
            ),
            reason="fast conversational answer or 1-sentence clarification",
        ),
        UtilityCandidate(
            action="tactical_tool_lookup",
            flight_class="class_b_tactical",
            confidence=0.92 if tactical_match or explicit_code else 0.25,
            expected_info_gain=0.90,
            latency_sec=4.0,
            risk=0.45,
            utility=_score_utility(
                confidence=0.92 if tactical_match or explicit_code else 0.25,
                expected_info_gain=0.90,
                latency_sec=4.0,
                risk=0.45,
                interrupt_cost=voice_interrupt_mult,
            ),
            reason="single bounded tool lookup or action",
        ),
        UtilityCandidate(
            action="specialist_async_consult",
            flight_class="class_c_specialist",
            confidence=0.93 if specialist_match else 0.15,
            expected_info_gain=0.95,
            latency_sec=2.0,  # async handoff returns voice immediately
            risk=0.35,
            utility=_score_utility(
                confidence=0.93 if specialist_match else 0.15,
                expected_info_gain=0.95,
                latency_sec=2.0,
                risk=0.35,
                interrupt_cost=1.0,
            ),
            reason="delegate multi-source research to Oracle/Nova asynchronously",
        ),
        UtilityCandidate(
            action="development_workstream_handoff",
            flight_class="class_d_development",
            confidence=0.96 if (dev_match or latched_dev) else 0.10,
            expected_info_gain=0.98,
            latency_sec=2.0,  # async dispatch returns live card immediately
            risk=0.35,
            utility=_score_utility(
                confidence=0.96 if (dev_match or latched_dev) else 0.10,
                expected_info_gain=0.98,
                latency_sec=2.0,
                risk=0.35,
                interrupt_cost=1.0,
            ),
            reason="promote repo/code/test work to Development workstream",
        ),
    ]
    ranked = tuple(sorted(candidates, key=lambda c: c.utility, reverse=True))
    sterile_enabled = is_sterile_cockpit_enabled()

    if dev_match or latched_dev:
        return FlightDecision(
            flight_class="class_d_development",
            sla_seconds=3.0,
            max_inline_tool_calls=1,
            sterile_cockpit=sterile_enabled and not explicit_code,
            allow_execute_code=explicit_code,
            recommended_specialist="Atlas",
            handoff_to_development=True,
            reason="development_hysteresis_latch" if (latched_dev and not dev_match) else "development_engineering_intent",
            latched_by_hysteresis=bool(latched_dev and not dev_match),
            candidates=ranked,
        )

    if specialist_match:
        return FlightDecision(
            flight_class="class_c_specialist",
            sla_seconds=3.0,
            max_inline_tool_calls=1,
            sterile_cockpit=sterile_enabled and not explicit_code,
            allow_execute_code=explicit_code,
            recommended_specialist="Oracle",
            handoff_to_development=False,
            reason="deep_research_specialist_consult",
            candidates=ranked,
        )

    if tactical_match or explicit_code:
        return FlightDecision(
            flight_class="class_b_tactical",
            sla_seconds=12.0,
            max_inline_tool_calls=3,
            sterile_cockpit=sterile_enabled and not explicit_code,
            allow_execute_code=explicit_code,
            recommended_specialist=None,
            handoff_to_development=False,
            reason="explicit_code_execution" if explicit_code else "tactical_bounded_lookup",
            candidates=ranked,
        )

    return FlightDecision(
        flight_class="class_a_chat",
        sla_seconds=3.0,
        max_inline_tool_calls=1,
        sterile_cockpit=sterile_enabled,
        allow_execute_code=False,
        recommended_specialist=None,
        handoff_to_development=False,
        reason="conversational_recall_or_dialogue",
        candidates=ranked,
    )


def filter_tool_names_for_sterile_cockpit(
    tool_names: Sequence[str],
    user_message: str,
    *,
    decision: FlightDecision | None = None,
    is_voice: bool = False,
) -> list[str]:
    """Strip exploratory code-execution tools on Sterile Cockpit turns.

    Keeps ``request_tool`` intact so the agent still has an explicit escalation
    path if genuinely needed, while preventing flash models from defaulting to
    blind ``execute_code`` search loops on conversational turns.
    """
    if not is_sterile_cockpit_enabled():
        return list(tool_names)
    dec = decision or classify_flight_envelope(user_message, is_voice=is_voice)
    if not dec.sterile_cockpit or dec.allow_execute_code:
        return list(tool_names)
    return [name for name in tool_names if name not in STERILE_STRIPPED_TOOLS]


def flight_envelope_prompt_directive(decision: FlightDecision) -> str:
    """Compact system/turn directive describing the active flight envelope."""
    if decision.flight_class == "class_a_chat":
        return (
            "[FLIGHT ENVELOPE: CLASS A - CONVERSATIONAL] Keep this reply fast and natural. "
            "Answer directly from conversation/memory or ask one short clarifying question "
            "instead of running exploratory scripts."
        )
    if decision.flight_class == "class_b_tactical":
        return (
            "[FLIGHT ENVELOPE: CLASS B - TACTICAL] Use at most 1-2 targeted tools and answer "
            "within 10 seconds. If a lookup returns nothing, ask one clarifying question."
        )
    if decision.flight_class == "class_c_specialist":
        who = decision.recommended_specialist or "Oracle"
        return (
            f"[FLIGHT ENVELOPE: CLASS C - SPECIALIST] Deep research request. Acknowledge "
            f"briefly and delegate the multi-source lookup to {who} asynchronously rather "
            "than blocking the live conversation."
        )
    return (
        "[FLIGHT ENVELOPE: CLASS D - DEVELOPMENT] Engineering/code work detected. Do not "
        "hack this inline with chat scripts; promote it into a Development workstream or "
        "ticket with a crisp brief and return status to the user."
    )
