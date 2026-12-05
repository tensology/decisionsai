"""Orchestrator 4-lane triage differentiating conversation, direct tasks, project pipelines, and initiative."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from distr.core.agent.input_mode import requested_input_mode
from distr.core.agent.services.llm.fast_action_detector import FastActionDetector
from distr.core.agent.tool_relevance import (
    DEVELOPMENT_GROUP,
    explicit_mail_providers,
    intent_tool_names,
)
from distr.core.workflow.execution_router import decide_execution


LANE_CONVERSATION = "conversation"
LANE_DIRECT_TASK = "direct_task"
LANE_PROJECT_PIPELINE = "project_pipeline"
LANE_INITIATIVE = "initiative"

_PROJECT_PIPELINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:jira|proj-\d+|ticket\s*#?\d+|pull\s+request|\bpr\b|branch|commit\s+and\s+push|redeploy|deploy)\b", re.I),
    re.compile(r"\b(?:fix\s+(?:the\s+)?(?:bug|issue|error|crash|regression)|implement|refactor|migrate|add\s+a\s+feature|write\s+tests?\s+for)\b", re.I),
    re.compile(r"\b(?:development\s+thread|development\s+area|kanban|workflow\s+run|pipeline)\b", re.I),
    re.compile(r"\b(?:merrypak|auctionnow|spoortrack|relightsa|snuza|player1sport|decisionsai|tensology)\b.{0,80}\b(?:bug|fix|feature|test|build|deploy|ticket|voucher|api|page|endpoint|table|db)\b", re.I),
)

_DIRECT_ASSISTANT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:gmail|email|emails|inbox|mailshot|calendar|gcal|meeting|reminder)\b", re.I),
    re.compile(r"\b(?:clipboard|paste|dictation|type\s+this|read\s+aloud)\b", re.I),
    re.compile(r"\b(?:hard\s+drive|disk\s+space|downloads\s+folder|clean\s*up|large\s+files|old\s+installers)\b", re.I),
    re.compile(r"\b(?:check\s+if|is\s+[\w.-]+\.(?:com|co\.za|org|io|net)\s+(?:up|down|online|reachable)|site\s+(?:up|down|health))\b", re.I),
    re.compile(r"\b(?:open|reload|refresh|mute|volume|next\s+track|previous\s+track|screenshot)\b", re.I),
)

_FOLLOWUP_MAX_WORDS = 8
_CONVERSATIONAL_ONLY = re.compile(
    r"^(?:hey|hi|hello|morning|thanks?|thank\s+you|okay|ok|alright|cool|nice|yeah|yes|no|sure|tell\s+me\s+a\s+story|what\s+do\s+you\s+think)\b",
    re.I,
)

_DETECTOR: FastActionDetector | None = None


def _fast_detector() -> FastActionDetector:
    global _DETECTOR
    if _DETECTOR is None:
        _DETECTOR = FastActionDetector()
    return _DETECTOR


@dataclass(frozen=True)
class LaneDecision:
    lane: str
    reason: str
    expected_tools: tuple[str, ...] = ()
    fast_action_tool: str | None = None
    execution_mode: str | None = None
    signals: tuple[str, ...] = field(default_factory=tuple)


def classify_orchestrator_lane(
    user_text: str,
    *,
    history: Sequence[dict[str, str]] | None = None,
    available_tools: Sequence[str] | None = None,
    is_proactive_trigger: bool = False,
) -> LaneDecision:
    """Classify an incoming human message or trigger into one of the 4 orchestrator lanes.

    Uses real production DecisionsAI routing seams so battlefield tests validate
    actual runtime behavior rather than duplicated heuristics.
    """
    text = " ".join(str(user_text or "").split())
    if is_proactive_trigger:
        return LaneDecision(lane=LANE_INITIATIVE, reason="proactive_trigger", signals=("proactive",))

    if not text:
        return LaneDecision(lane=LANE_CONVERSATION, reason="empty_input")

    from distr.core.agent.tool_intents import is_non_imperative_or_meta_utterance

    if is_non_imperative_or_meta_utterance(text, include_hypotheticals=False):
        return LaneDecision(
            lane=LANE_CONVERSATION,
            reason="reflective_or_meta_utterance",
            signals=("meta_conversation",),
        )

    # 1. Direct microphone mode switch (including spoken filler & STT homophones)
    mode_req = requested_input_mode(text)
    if mode_req:
        return LaneDecision(
            lane=LANE_DIRECT_TASK,
            reason=f"input_mode:{mode_req}",
            expected_tools=("mode_control",),
            fast_action_tool="mode_control",
            signals=("mode_control",),
        )

    # 2. Fast action detector (reload, volume, clipboard, open app, etc.)
    fa = _fast_detector().detect(text)
    if fa is not None and getattr(fa, "tool_name", ""):
        return LaneDecision(
            lane=LANE_DIRECT_TASK,
            reason=f"fast_action:{fa.tool_name}",
            expected_tools=(fa.tool_name,),
            fast_action_tool=fa.tool_name,
            signals=(f"fast:{fa.tool_name}",),
        )

    # 3. Project / Development pipeline work (code, client tickets, builds, Dev area)
    if any(p.search(text) for p in _PROJECT_PIPELINE_PATTERNS) or DEVELOPMENT_GROUP.matches(text):
        plan = decide_execution(text, source="web")
        pinned = tuple(sorted(
            t for t in intent_tool_names(text)
            if not available_tools or t in available_tools
        ))
        tools = pinned or ("development_control", "kanban_ticket")
        return LaneDecision(
            lane=LANE_PROJECT_PIPELINE,
            reason="project_or_development_request",
            expected_tools=tools,
            execution_mode=str(plan.get("mode") or "direct"),
            signals=tuple(plan.get("signals") or ("development",)),
        )

    # 4. Mail / Calendar / Personal assistant direct tasks (single-turn or short follow-up)
    explicit_tensology_mail, explicit_google_mail = explicit_mail_providers(text)
    providers: set[str] = set()
    if explicit_google_mail:
        providers.add("gmail")
    if explicit_tensology_mail:
        providers.add("mailshot")
    pinned = tuple(sorted(
        t for t in intent_tool_names(text)
        if not available_tools or t in available_tools
    ))
    if providers or pinned or any(p.search(text) for p in _DIRECT_ASSISTANT_PATTERNS):
        tools: list[str] = list(pinned)
        if "gmail" in providers and "google_workspace" not in tools:
            tools.append("google_workspace")
        if "mailshot" in providers and "tensology_workspace" not in tools:
            tools.append("tensology_workspace")
        return LaneDecision(
            lane=LANE_DIRECT_TASK,
            reason="direct_assistant_task",
            expected_tools=tuple(sorted(set(tools))),
            signals=tuple(sorted(providers)) or ("direct_task",),
        )

    # 5. Short conversational follow-up inheriting recent direct-task context (e.g. "It's Roland.")
    words = text.split()
    if history and len(words) <= _FOLLOWUP_MAX_WORDS and not _CONVERSATIONAL_ONLY.match(text):
        for prev in reversed(history[-4:]):
            if prev.get("role") != "user":
                continue
            prev_text = str(prev.get("content") or "").strip()
            if not prev_text:
                continue
            prev_decision = classify_orchestrator_lane(prev_text, history=None, available_tools=available_tools)
            if prev_decision.lane in {LANE_DIRECT_TASK, LANE_PROJECT_PIPELINE}:
                return LaneDecision(
                    lane=prev_decision.lane,
                    reason=f"followup_inherited:{prev_decision.reason}",
                    expected_tools=prev_decision.expected_tools,
                    execution_mode=prev_decision.execution_mode,
                    signals=("followup", *prev_decision.signals),
                )
            break

    # 6. Plain conversation (stories, brainstorming, thinking aloud, casual chat)
    return LaneDecision(
        lane=LANE_CONVERSATION,
        reason="plain_conversation",
        expected_tools=(),
        signals=("conversation",),
    )
