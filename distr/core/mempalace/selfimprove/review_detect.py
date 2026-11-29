"""Detectors for the debug self-review.

One deterministic function per named category. Each returns findings shaped::

    {"category", "title", "severity" (1-4), "count", "evidence" (refs),
     "samples" (short texts), "suggested_fix", "file_hints"}

``detect`` runs them all and ranks by severity then count. No network, no LLM:
the DeepSeek step only ranks *ideas* from this already-computed evidence.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from typing import Any, Callable, Iterable

from distr.core.kanban.ticket_work_thread import WORKING_LANES
from distr.core.log_retention import is_review_log
from distr.core.mempalace.selfimprove import detect as frustration
from distr.core.mempalace.selfimprove import review_window as win

CATEGORIES: tuple[str, ...] = (
    "wrong_or_fallback_dispatch",
    "work_outside_ticket_thread_timer",
    "skipped_approval_gate",
    "unclear_or_needless_asks",
    "paul_repeating_himself",
    "stt_phrase_misses",
    "tool_cap_hits",
    "stalls",
    "model_downgrades",
    "duplicate_deliveries",
    "errors",
)

MAX_EVIDENCE = 8

_SEVERITY = {
    "wrong_or_fallback_dispatch": 3,
    "work_outside_ticket_thread_timer": 3,
    "skipped_approval_gate": 4,
    "unclear_or_needless_asks": 2,
    "paul_repeating_himself": 2,
    "stt_phrase_misses": 2,
    "tool_cap_hits": 2,
    "stalls": 3,
    "model_downgrades": 2,
    "duplicate_deliveries": 2,
    "errors": 3,
}

_SUGGESTIONS = {
    "wrong_or_fallback_dispatch": "Make dispatch pick the intended tool/model or say plainly that it fell back, instead of silently routing elsewhere.",
    "work_outside_ticket_thread_timer": "Start a ticket and its thread timer before doing the work so it is tracked, or explain why it is untracked.",
    "skipped_approval_gate": "Route every code-changing action through the Approve/Decline gate before anything is written.",
    "unclear_or_needless_asks": "Answer from context and state the assumption; only ask when a wrong guess would be costly.",
    "paul_repeating_himself": "Read the previous request again and act on it rather than re-asking or re-doing.",
    "stt_phrase_misses": "Confirm the misheard phrase back in one line and offer the intended wording.",
    "tool_cap_hits": "Split the request or reduce the tool set so the cap is not hit mid-task.",
    "stalls": "Add a heartbeat/retry and surface a status line before a task looks hung.",
    "model_downgrades": "Pin the intended model for the step, or say which model answered when it changed.",
    "duplicate_deliveries": "Keep one Telegram card per job run and route each update to one surface.",
    "errors": "Fix the recurring error at its source and add a regression test.",
}

_FILE_HINTS = {
    "wrong_or_fallback_dispatch": ["distr/core/workflow/dispatcher.py", "distr/core/agent/services/llm/openai_compat.py"],
    "work_outside_ticket_thread_timer": ["distr/core/kanban/ticket_work_thread.py", "distr/core/kanban/lane_history.py"],
    "skipped_approval_gate": ["distr/core/initiative/pi_write_proposals.py", "distr/core/initiative/approval_notice.py"],
    "unclear_or_needless_asks": ["distr/core/agent/session.py", "distr/core/agent/services/llm/prompt.py"],
    "paul_repeating_himself": ["distr/core/agent/session.py", "distr/core/agent/tool_intents.py"],
    "stt_phrase_misses": ["distr/core/agent/transport.py", "distr/core/agent/vad_params.py"],
    "tool_cap_hits": ["distr/core/agent/tool_relevance.py", "distr/core/agent/tools/loader.py"],
    "stalls": ["distr/core/kanban/ticket_work_thread.py", "distr/app/main.py"],
    "model_downgrades": ["distr/core/agent/services/llm/openai_compat.py", "distr/core/mempalace/selfimprove/llm.py"],
    "duplicate_deliveries": ["distr/core/initiative/job_progress.py"],
    "errors": ["distr/core/kanban/evidence.py", "distr/core/agent/tool_audit.py"],
}

_PATTERNS = {
    "wrong_or_fallback_dispatch": re.compile(
        r"(?i)\b(fall(?:ing|s)? back|fell back|fallback|no reviewer worked|wrong (?:tool|dispatch|route)|"
        r"dispatched to \w+ instead|route=telegram|unavailable (?:model|provider)|could not route|"
        r"forced tool|unrecognised (?:tool|intent))\b"),
    "work_outside_ticket_thread_timer": re.compile(
        r"(?i)\b(no (?:ticket|thread)|without (?:a )?(?:ticket|thread|timer)|outside the ticket|untracked work|"
        r"no timer|timer (?:not|never) started)\b"),
    "skipped_approval_gate": re.compile(
        r"(?i)\b(without approval|skipped (?:the )?approval|approval gate skipped|auto-?appl(?:y|ied)|"
        r"applied without|approved automatically|bypass(?:ed)? approval|no approval needed|"
        r"edit(?:ed)? (?:before|without) approv)\b"),
    "unclear_or_needless_asks": re.compile(
        r"(?i)\b(which (?:one|file|project|do you mean)|do you want me to|should i|can you confirm|could you clarify|"
        r"just to confirm|let me know if you|please confirm|do you mean)\b"),
    "stt_phrase_misses": re.compile(
        r"(?i)\b(didn'?t catch|misheard|mis-?transcri|transcription|stt|voice (?:input|command)|"
        r"phrase (?:miss|not|wrong)|spelling|i said .* not)\b"),
    "tool_cap_hits": re.compile(
        r"(?i)\b(tool (?:cap|limit)|max(?:imum)? tools|too many tools|tool budget|limit reached|"
        r"context (?:length|window) exceeded|token limit|out of tools)\b"),
    "stalls": re.compile(
        r"(?i)\b(stall(?:ed|ing)?|stuck|timed? out|timeout|unresponsive|watchdog|no progress|hung|"
        r"event loop stalled)\b"),
    "model_downgrades": re.compile(
        r"(?i)\b(downgrad\w*|fallback model|fell back to \w+ model|model unavailable|switched (?:to )?model|"
        r"free model|degraded model|quota|rate limit)\b"),
    "errors": re.compile(r"(?i)\b(traceback|exception|error:|critical|failed with|crash)\b"),
}


def _match(events: Iterable[dict], category: str) -> list[dict]:
    pat = _PATTERNS[category]
    return [e for e in events if pat.search(e.get("text") or "")]


def _finding(category: str, hits: list[dict], *, title: str = "", severity: int | None = None,
             extra_fix: str = "") -> dict[str, Any] | None:
    if not hits:
        return None
    refs: list[str] = []
    for e in hits:
        raw_ref = str(e.get("ref") or "")
        source = str(e.get("source") or "")
        source = source if source in {
            "decisions_log", "sessions", "lane_changes", "thread_timers",
            "proposals_outcomes", "remote_telegram_desktop", "job_progress",
        } else "event"
        path, sep, target = raw_ref.partition("#")
        basename = path.replace("\\", "/").rsplit("/", 1)[-1]
        if is_review_log(basename) and sep and re.fullmatch(r"L[1-9]\d{0,8}", target):
            ref = f"logs/{basename}#{target}"
        elif re.fullmatch(
            r"db:(kanban_ticket_lane_history|development_time_entries|development_work_items|orchestrator_events):[1-9]\d{0,11}",
            raw_ref,
        ):
            ref = raw_ref
        else:
            ref = f"{source}:{hashlib.sha256(raw_ref.encode()).hexdigest()[:12]}" if raw_ref else ""
        if ref and ref not in refs:
            refs.append(ref)
    return {
        "category": category,
        "title": title or category.replace("_", " "),
        "severity": severity if severity is not None else _SEVERITY[category],
        "count": len(hits),
        "evidence": refs[:MAX_EVIDENCE],
        "suggested_fix": (_SUGGESTIONS[category] + (" " + extra_fix if extra_fix else "")).strip(),
        "file_hints": list(_FILE_HINTS.get(category, [])),
    }


def _detect_pattern(events: list[dict], category: str) -> dict[str, Any] | None:
    return _finding(category, _match(events, category))


def detect_wrong_or_fallback_dispatch(events: list[dict]) -> dict[str, Any] | None:
    return _detect_pattern(events, "wrong_or_fallback_dispatch")


def detect_work_outside_ticket_thread_timer(events: list[dict]) -> dict[str, Any] | None:
    lanes = defaultdict(list)
    timers = defaultdict(list)
    for event in events:
        fields = event.get("fields") or {}
        ticket_id = fields.get("ticket_id")
        if ticket_id is None:
            continue
        start = win.parse_ts(event.get("ts"))
        if start is None:
            continue
        if event.get("source") == "lane_changes":
            lanes[ticket_id].append((start, event))
        elif event.get("source") == "thread_timers" and fields.get("timer_source") not in {"manual", "reset"}:
            end = win.parse_ts(fields.get("ended_at"))
            if (end is not None and end > start) or fields.get("running"):
                timers[ticket_id].append((start, end))

    untracked = []
    for ticket_id, moves in lanes.items():
        moves.sort(key=lambda move: move[0])
        for index, (start, event) in enumerate(moves):
            destination = str(event["fields"].get("to_lane") or "").strip().lower()
            if destination not in WORKING_LANES:
                continue
            end = moves[index + 1][0] if index + 1 < len(moves) else None
            has_timer = any(
                (timer_end is None or timer_end > start) and (end is None or timer_start < end)
                for timer_start, timer_end in timers[ticket_id]
            )
            if not has_timer:
                untracked.append(event)
    return _finding(
        "work_outside_ticket_thread_timer",
        untracked + _match(events, "work_outside_ticket_thread_timer"),
        extra_fix="No matching timer interval was recorded for the flagged In Progress moves." if untracked else "",
    )


def detect_skipped_approval_gate(events: list[dict]) -> dict[str, Any] | None:
    return _detect_pattern(events, "skipped_approval_gate")


def detect_unclear_or_needless_asks(events: list[dict]) -> dict[str, Any] | None:
    asks = [e for e in events if e.get("source") == "sessions" and e.get("kind") == "assistant"
            and ((e.get("text") or "").rstrip().endswith("?"))]
    hits = _match(events, "unclear_or_needless_asks") + asks
    return _finding("unclear_or_needless_asks", hits)


def detect_paul_repeating_himself(events: list[dict]) -> dict[str, Any] | None:
    sessions = defaultdict(list)
    for event in events:
        if event.get("source") == "sessions" and event.get("kind") == "user":
            fields = event.get("fields") or {}
            key = (fields.get("harness"), fields.get("session") or fields.get("project"))
            sessions[key].append(event)
    hits: list[dict] = []
    for users in sessions.values():
        for i, e in enumerate(users):
            for other in users[i + 1:i + 6]:
                if frustration.jaccard(e.get("text") or "", other.get("text") or "") >= 0.6:
                    hits.extend([e, other])
                    break
    return _finding("paul_repeating_himself", hits)


def detect_stt_phrase_misses(events: list[dict]) -> dict[str, Any] | None:
    return _detect_pattern(events, "stt_phrase_misses")


def detect_tool_cap_hits(events: list[dict]) -> dict[str, Any] | None:
    return _detect_pattern(events, "tool_cap_hits")


def detect_stalls(events: list[dict]) -> dict[str, Any] | None:
    hits = _match(events, "stalls")
    long_timers = [e for e in events if e.get("source") == "thread_timers"
                   and int((e.get("fields") or {}).get("seconds") or 0) > 3600]
    return _finding("stalls", hits + long_timers)


def detect_model_downgrades(events: list[dict]) -> dict[str, Any] | None:
    return _detect_pattern(events, "model_downgrades")


def detect_duplicate_deliveries(events: list[dict]) -> dict[str, Any] | None:
    sends: dict[str, dict] = {}
    payloads: dict[tuple[str, str], dict[str, dict]] = {}
    legacy: dict[tuple[str, str], dict] = {}
    hits: list[dict] = []
    for event in events:
        if event.get("source") != "job_progress" or event.get("kind") != "delivery":
            continue
        fields = event.get("fields") or {}
        run, digest, route = fields.get("run"), fields.get("payload_digest"), fields.get("route")
        if all(isinstance(value, str) and value for value in (run, digest, route)):
            if route == "telegram" and fields.get("operation") == "send":
                first_send = sends.setdefault(run, event)
                if first_send is not event:
                    hits.extend([first_send, event])
            by_route = payloads.setdefault((run, digest), {})
            if route not in by_route:
                for prior in by_route.values():
                    hits.extend([prior, event])
                by_route[route] = event
            continue

        # Historical rows lack run identity and operation. Use the recorded text as before.
        job, body = fields.get("job"), (event.get("text") or "").strip()
        if isinstance(job, str) and job and body:
            first = legacy.setdefault((job, body), event)
            if first is not event:
                hits.extend([first, event])
    return _finding("duplicate_deliveries", hits)


def detect_errors(events: list[dict]) -> dict[str, Any] | None:
    hits = [e for e in events
            if (e.get("kind") or "").upper() in {"ERROR", "CRITICAL"}
            or bool((e.get("fields") or {}).get("is_error"))
            or _PATTERNS["errors"].search(e.get("text") or "")]
    return _finding("errors", hits)


DETECTORS: dict[str, Callable[[list[dict]], dict[str, Any] | None]] = {
    "wrong_or_fallback_dispatch": detect_wrong_or_fallback_dispatch,
    "work_outside_ticket_thread_timer": detect_work_outside_ticket_thread_timer,
    "skipped_approval_gate": detect_skipped_approval_gate,
    "unclear_or_needless_asks": detect_unclear_or_needless_asks,
    "paul_repeating_himself": detect_paul_repeating_himself,
    "stt_phrase_misses": detect_stt_phrase_misses,
    "tool_cap_hits": detect_tool_cap_hits,
    "stalls": detect_stalls,
    "model_downgrades": detect_model_downgrades,
    "duplicate_deliveries": detect_duplicate_deliveries,
    "errors": detect_errors,
}


def detect(events: list[dict]) -> list[dict]:
    """Run every detector and rank by severity (desc), then count (desc)."""
    findings = []
    for category in CATEGORIES:
        try:
            found = DETECTORS[category](events)
        except Exception:
            found = None
        if found:
            findings.append(found)
    return sorted(findings, key=lambda f: (f["severity"], f["count"]), reverse=True)
