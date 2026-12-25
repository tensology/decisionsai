"""Surface-neutral actionability gate: conversation vs work.

This runs before a WorkItem is created (from an orchestrator/Telegram/remote/
voice request). It is deliberately conservative: clear remarks, questions,
status checks and hypotheticals never create work; clear imperatives do; vague
work ("fix it") asks one clarifying question first.
"""
from __future__ import annotations

import re
from typing import Any

_NO_ACTION_RE = re.compile(
    r"(?i)\b(?:do not|don'?t|dont)\s+(?:try\s+to\s+)?(?:do|change|create|make|send|write|delete|move|touch|run|execute|modify|update)\b"
    r"|\b(?:stop|never\s*mind|nevermind|hold\s*off|cancel\s+that|forget\s+it)\b"
)
_ACK_RE = re.compile(
    r"(?i)^\s*(?:thanks|thank\s+you|thx|ok(?:ay)?|sure|yes|yeah|yep|no|nope|cool|nice|great|"
    r"awesome|perfect|got\s+it|understood|fine|alright|noted|lol|haha|👍)[\s.!?,]*$"
)
_ACK_WORDS = {
    "thanks", "thank", "you", "thx", "ok", "okay", "sure", "yes", "yeah", "yep", "no", "nope",
    "cool", "nice", "great", "awesome", "perfect", "got", "it", "understood", "fine", "alright",
    "alright", "noted", "lol", "haha", "that", "looks", "sounds", "good", "very", "much",
}
_GREETING_RE = re.compile(r"(?i)^\s*(?:hi|hello|hey|so|well|ok(?:ay)?)[,!.\s]+")
_HYPOTHETICAL_RE = re.compile(
    r"(?i)\b(?:what\s+if|suppose|imagine|what\s+would\s+happen|how\s+would|"
    r"would\s+it\s+be\s+possible|should\s+we|do\s+you\s+think|why\s+don'?t\s+we)\b"
)
_STATUS_RE = re.compile(
    r"(?i)^\s*(?:what(?:'s|\s+is)\s+the\s+status|status\s+of|where\s+are\s+we|how(?:'s|\s+is)\s+"
    r"(?:it|the\s+(?:work|run|ticket|thread))\s+going|is\s+it\s+done|are\s+we\s+done|did\s+"
    r"(?:you|it)\s+(?:finish|complete|work)|any\s+progress|what(?:'s|\s+has)\s+happened)\b"
)
_QUESTION_START_RE = re.compile(
    r"(?i)^\s*(?:what|why|how|where|when|who|which|whose|is|are|was|were|do|does|did|"
    r"can|could|would|will|should|have|has)\b"
)
_WORK_VERB = (
    r"fix|add|create|update|change|remove|delete|rename|refactor|make|build|write|edit|"
    r"move|replace|set|run|execute|start|deploy|investigate|check|test|verify|review|debug|"
    r"resolve|patch|adjust|tighten|prepare|persist|advance|implement|ship|publish|install|"
    r"configure|clean|split|merge|extract|document|redo|finish|complete|open|close|send|"
    r"copy|sync|migrate|restore|enable|disable|apply|schedule|queue|restart|stop|remove|"
    r"continue|resume|retry|proceed|try\s+again"
)
_WORK_REQUEST_RE = re.compile(
    rf"(?i)^\s*(?:please\s+|kindly\s+|also\s+|and\s+|now\s+|then\s+|"
    rf"(?:can|could|would|will)\s+you\s+(?:please\s+)?|"
    rf"i\s+(?:need|want)\s+you\s+to\s+|i\s+need\s+to\s+|we\s+need\s+to\s+|"
    rf"go\s+ahead\s+and\s+|let(?:'s|\s+us)\s+)*"
    rf"(?:{_WORK_VERB})\b"
)
_EXPLICIT_REQUEST_RE = re.compile(
    rf"(?i)\b(?:please|can\s+you|could\s+you|would\s+you|will\s+you|i\s+need\s+you\s+to|"
    rf"i\s+want\s+you\s+to|go\s+ahead\s+and|let(?:'s|\s+us))\b[^.?!\n]{{0,80}}\b(?:{_WORK_VERB})\b"
    r"|\b(?:create|open|start|run|make)\s+(?:a\s+|the\s+)?(?:ticket|task|workflow|thread)\b"
    r"|\b(?:fix|update|change|add|remove|implement|build|create)\s+(?:the|this|that|a|an)\b"
)
_STATUS_WORDS = {"status", "progress", "update?"}
_VAGUE_OBJECTS = {
    "it", "this", "that", "them", "these", "those", "me", "us", "something", "anything",
    "stuff", "things", "better", "more", "again",
}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _classify_actionability(text: str, *, surface: str = "orchestrator", project_id: int | None = None) -> dict[str, Any]:
    """Classify one request into conversation/status/question/remark/work_*."""
    raw = str(text or "").strip()
    result: dict[str, Any] = {
        "surface": str(surface or "orchestrator")[:40],
        "project_scope": project_id is not None,
        "actionable": False,
        "needs_clarification": False,
        "confidence": 0.9,
        "reason": "",
        "reply": "",
    }
    if not raw:
        return {**result, "kind": "conversation", "reason": "empty"}
    no_action_match = _NO_ACTION_RE.search(raw)
    if no_action_match:
        # A "do not change X" constraint inside an explicit work request must not
        # turn the whole request into conversation.
        before = raw[:no_action_match.start()]
        work_verb_before = re.search(rf"(?i)\b(?:{_WORK_VERB})\b", before)
        if not work_verb_before:
            return {**result, "kind": "conversation", "reason": "explicit no-action or stop wording"}
    if _ACK_RE.match(raw):
        return {**result, "kind": "remark", "reason": "acknowledgement or thanks"}
    raw_words = _words(raw)
    if raw_words and len(raw_words) <= 8 and all(word in _ACK_WORDS for word in raw_words):
        return {**result, "kind": "remark", "reason": "acknowledgement or thanks"}
    cleaned = _GREETING_RE.sub("", raw).strip() or raw
    lowered = raw.lower()
    if _STATUS_RE.match(raw) and not _EXPLICIT_REQUEST_RE.search(raw):
        return {**result, "kind": "status", "reason": "status or progress question"}
    if _HYPOTHETICAL_RE.search(raw):
        return {**result, "kind": "question", "reason": "hypothetical or discussion wording"}

    work_match = bool(
        _WORK_REQUEST_RE.match(cleaned)
        or _EXPLICIT_REQUEST_RE.search(raw)
        or re.search(rf"(?i)\b(?:please\s+)?(?:{_WORK_VERB})\b", cleaned) and not _QUESTION_START_RE.match(cleaned)
        and not lowered.rstrip().endswith("?")
    )
    if work_match:
        # Imperative or polite request with a work verb. Very short/vague asks ask first.
        stripped = _WORK_REQUEST_RE.sub("", cleaned, count=1)
        words = [word for word in _words(stripped) if word not in {"please", "now", "also", "and", "then"}]
        if not words or all(word in _VAGUE_OBJECTS for word in words):
            return {
                **result,
                "kind": "work_candidate",
                "actionable": False,
                "needs_clarification": True,
                "confidence": 0.55,
                "reason": "work verb without a concrete outcome",
                "reply": "What specifically should I change, and what result should I verify?",
            }
        return {**result, "kind": "work_execute", "actionable": True, "confidence": 0.9,
                "reason": "explicit work request"}

    if re.match(r"(?i)^\s*(?:do|handle|sort|take\s+care\s+of)\s+(?:something|this|that|it)\b", cleaned):
        return {
            **result,
            "kind": "work_candidate",
            "actionable": False,
            "needs_clarification": True,
            "confidence": 0.5,
            "reason": "vague work request",
            "reply": "What specifically should I change, and what result should I verify?",
        }
    if _QUESTION_START_RE.match(cleaned) or cleaned.rstrip().endswith("?"):
        return {**result, "kind": "question", "reason": "question without an action request"}
    return {**result, "kind": "conversation", "reason": "no work request detected"}


def classify_actionability(text: str, *, surface: str = "orchestrator", project_id: int | None = None) -> dict[str, Any]:
    """Classify one request and attach advisory altitude/depth hints."""
    result = _classify_actionability(text, surface=surface, project_id=project_id)
    try:
        from distr.core.workflow.altitude import normalize_request

        actionable = str(result.get("kind") or "").startswith("work_")
        hints = normalize_request(str(text or ""), actionable=actionable)
        result.setdefault("altitude_hint", hints.get("altitude"))
        result.setdefault("depth_hint", hints.get("depth"))
        result.setdefault("response_policy_hint", hints.get("response_policy"))
    except Exception:
        result.setdefault("altitude_hint", None)
        result.setdefault("depth_hint", None)
        result.setdefault("response_policy_hint", None)
    return result

