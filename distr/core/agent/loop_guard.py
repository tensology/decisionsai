"""Guards that stop an agent loop from spinning without telling anyone.

* ``ReadLoopGuard`` counts consecutive read-only tool calls (read, grep, ls,
  find, list, get…) since the last write/command/answer. On 18 Nov a
  Development turn made 80+ Read/Grep/Ls calls with no edit until the owner stopped
  it by hand. The guard first nudges the model to act or answer, then stops the
  loop with a plain explanation.
* ``round_cap_notice`` is the message the user gets when the chat tool loop hits
  its round cap, instead of a silent log warning.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)

_READ_NAMES = {
    "read", "read_file", "grep", "ls", "find", "glob", "search", "cat", "view", "list_dir",
    "list_files", "file_search", "codebase_search", "search_files", "rg", "open_file",
    "memory_read", "memory_search", "web_fetch", "web_search", "accessibility_tree",
    "screenshot_analyzer", "terminal_overview", "developer_context", "system_info",
    "vision_analyzer", "vision_probe", "document_extractor", "pdf_page_extractor",
}
_READ_PREFIXES = ("read", "get", "list", "find", "search", "grep", "show", "inspect", "check", "fetch", "view", "ls")
_READ_ACTIONS = ("get", "list", "read", "search", "find", "show", "status", "overview", "check", "inspect", "preview", "extract")
_PROGRESS_RESET_READ_TOOLS = frozenset({
    "vision_analyzer", "document_extractor", "pdf_page_extractor",
})


_EXECUTE_CODE_WRITE_RE = __import__("re").compile(
    r"(?:\bopen\s*\([^)]*,\s*['\"][wax+]|write_text\b|write_bytes\b|\.unlink\s*\(|"
    r"rmtree\b|\bmkdir\b|\bmakedirs\b|\bos\.remove\b|\bos\.rename\b|\bos\.replace\b|"
    r"\bshutil\.(?:move|copy|copy2|copytree)\b|\bpbcopy\b|\bgit\s+(?:commit|push|checkout|reset|add)\b|"
    r"\b(?:rm|mv|cp|touch|chmod|chown)\b)"
)
_EXECUTE_CODE_READ_DESC_RE = __import__("re").compile(
    r"\b(?:search|find|grep|inspect|list|look\s+for|check|read|spotlight|locate|scan|count|check|dump|show)\b",
    __import__("re").IGNORECASE,
)
_EXECUTE_CODE_READ_CODE_RE = __import__("re").compile(
    r"\b(?:grep|rg|mdfind|find|os\.walk|glob\.glob|rglob|pathlib|listdir|scandir)\b"
)


def is_read_call(tool_name: str, arguments: dict[str, Any] | None = None) -> bool:
    name = str(tool_name or "").strip().lower()
    args = arguments if isinstance(arguments, dict) else {}
    if name == "call_domain_tool":
        inner_name = str(args.get("tool_name") or "").strip().lower()
        inner_args = args.get("arguments")
        if inner_name:
            return is_read_call(inner_name, inner_args if isinstance(inner_args, dict) else {})
    if name == "file_operations":
        op = str(args.get("operation") or args.get("action") or "").strip().lower()
        if op:
            return op in {"read", "list", "find", "search", "stat", "exists"}
    if name == "execute_code":
        code = str(args.get("code") or "")
        desc = str(args.get("description") or "")
        if _EXECUTE_CODE_WRITE_RE.search(code):
            return False
        return bool(_EXECUTE_CODE_READ_DESC_RE.search(desc) or _EXECUTE_CODE_READ_CODE_RE.search(code))
    action = str(args.get("action") or "").strip().lower()
    if action:
        return action.startswith(_READ_ACTIONS) or action.endswith("overview")
    if name in _READ_NAMES:
        return True
    return name.startswith(_READ_PREFIXES)


def _fingerprint(tool_name: str, arguments: dict[str, Any] | None) -> str:
    args = {k: v for k, v in (arguments or {}).items() if k not in {"last_user_message", "is_telegram_request"}}
    raw = json.dumps([str(tool_name).lower(), args], sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()


def _env_int(name: str, default: int) -> int:
    try:
        return max(2, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


_NOVELTY_TOKEN_RE = __import__("re").compile(r"[a-z0-9_./-]{3,}")
_EMPTY_RESULT_RE = __import__("re").compile(
    r"^\s*(?:\[\s*\]|\{\s*\}|none|null|no\s+(?:results?|matches?|files?|memories|entries|data)\b|"
    r"error:|traceback\s+\(most\s+recent\s+call\s+last\)|failed\b|timed?\s*out\b)",
    __import__("re").IGNORECASE,
)


def _extract_result_tokens(text: str) -> set[str]:
    return set(_NOVELTY_TOKEN_RE.findall((text or "").lower()[:2000]))


@dataclass
class ReadLoopGuard:
    nudge_at: int
    stop_at: int
    repeat_stop_at: int = 4
    no_gain_stop_at: int = 2
    min_novelty_ratio: float = 0.12
    silent_budget_sec: float | None = None
    consecutive_reads: int = 0
    total_reads: int = 0
    consecutive_no_gain: int = 0
    nudged: bool = False
    tripped: bool = False
    silent_budget_tripped: bool = False
    repeats: dict[str, int] = field(default_factory=dict)
    seen_result_tokens: set[str] = field(default_factory=set)
    started_monotonic: float = field(default_factory=time.monotonic)
    reason: str = ""
    clock: Callable[[], float] = time.monotonic

    @classmethod
    def for_chat(cls) -> "ReadLoopGuard":
        return cls(
            nudge_at=_env_int("DECISIONS_CHAT_READ_NUDGE", 8),
            stop_at=_env_int("DECISIONS_CHAT_READ_STOP", 12),
            repeat_stop_at=3,
            no_gain_stop_at=_env_int("DECISIONS_CHAT_NO_GAIN_STOP", 2),
            silent_budget_sec=_env_float("DECISIONS_CHAT_SILENT_BUDGET_SEC", 30.0),
        )

    @classmethod
    def for_development(cls) -> "ReadLoopGuard":
        return cls(
            nudge_at=_env_int("DECISIONS_DEV_READ_NUDGE", 30),
            stop_at=_env_int("DECISIONS_DEV_READ_STOP", 60),
            repeat_stop_at=4,
            no_gain_stop_at=_env_int("DECISIONS_DEV_NO_GAIN_STOP", 5),
            silent_budget_sec=None,
        )

    def observe(self, tool_name: str, arguments: dict[str, Any] | None = None, *, read: bool | None = None) -> str:
        """Record one call. Returns "", "nudge" or "stop"."""
        if read is None:
            read = is_read_call(tool_name, arguments)
        if not read:
            self.consecutive_reads = 0
            self.consecutive_no_gain = 0
            self.repeats.clear()
            self.nudged = False
            self.started_monotonic = self.clock()
            return ""
        self.consecutive_reads += 1
        self.total_reads += 1
        key = _fingerprint(tool_name, arguments)
        self.repeats[key] = self.repeats.get(key, 0) + 1
        if self.repeats[key] >= self.repeat_stop_at:
            self.tripped = True
            self.reason = f"the same {tool_name} call was repeated {self.repeats[key]} times"
            return "stop"
        if self.consecutive_reads >= self.stop_at:
            self.tripped = True
            self.reason = f"{self.consecutive_reads} read-only calls in a row without changing anything or answering"
            return "stop"
        if self.consecutive_reads >= self.nudge_at and not self.nudged:
            self.nudged = True
            return "nudge"
        return ""

    def observe_result(self, tool_name: str, result_text: str, *, is_error: bool = False) -> str:
        """Information-Gain Entropy Guard: trip when consecutive tool outputs add no new facts."""
        text = str(result_text or "").strip()
        is_empty_or_err = bool(is_error or not text or _EMPTY_RESULT_RE.search(text))
        tokens = _extract_result_tokens(text)
        if is_empty_or_err or not tokens:
            novelty = 0.0
        elif not self.seen_result_tokens:
            novelty = 1.0
        else:
            new_tokens = tokens - self.seen_result_tokens
            novelty = len(new_tokens) / max(1, len(tokens))

        if tokens and not is_empty_or_err:
            self.seen_result_tokens.update(tokens)

        if novelty < self.min_novelty_ratio:
            self.consecutive_no_gain += 1
            if self.consecutive_no_gain >= self.no_gain_stop_at:
                self.tripped = True
                self.reason = (
                    f"{self.consecutive_no_gain} tool calls in a row ({tool_name}) returned "
                    "errors, empty output, or no new information"
                )
                return "stop"
        else:
            self.consecutive_no_gain = 0
            if str(tool_name or "").strip().lower() in _PROGRESS_RESET_READ_TOOLS:
                self.started_monotonic = self.clock()
        return ""

    def check_silent_budget(self, *, now_monotonic: float | None = None) -> str:
        """Return 'silent_budget' when silent tool work exceeds the voice latency budget."""
        if self.silent_budget_sec is None or self.total_reads < 1 or self.silent_budget_tripped:
            return ""
        now = self.clock() if now_monotonic is None else float(now_monotonic)
        elapsed = now - self.started_monotonic
        if elapsed >= self.silent_budget_sec:
            self.silent_budget_tripped = True
            self.tripped = True
            self.reason = (
                f"silent tool work reached {elapsed:.1f}s (budget {self.silent_budget_sec:.0f}s) "
                "without an answer"
            )
            return "silent_budget"
        return ""

    def nudge_message(self) -> str:
        return (
            f"[LOOP GUARD] You have made {self.consecutive_reads} read-only calls in a row. Stop exploring: "
            "either make the change, or answer the user with what you found and what is still unknown. "
            "Do not repeat reads you already made."
        )

    def stop_message(self, surface: str = "chat") -> str:
        where = "this Development turn" if surface == "development" else "this request"
        return (
            f"I stopped {where} because it was going in circles: {self.reason}. "
            "Nothing was changed after that point. Tell me which file or step to focus on, "
            "or say \"continue\" to let it keep looking."
        )


def round_cap_notice(rounds: int, pending_tools: list[str] | None = None) -> str:
    pending = ", ".join(sorted({t for t in (pending_tools or []) if t}))[:200]
    tail = f" It still wanted to run: {pending}." if pending else ""
    return (
        f"I hit my limit of {rounds} tool rounds for one message before finishing. Status: INCOMPLETE.{tail} "
        "What I did so far is above. Say \"continue\" and I'll pick up from there."
    )


def record_provider_stop(chat_id, report, *, turn_id=None):
    """Persist a provider stop before attempting any user-facing delivery."""
    if not chat_id:
        return report
    from datetime import datetime, timezone
    from distr.core.chat_turns import create_event
    from distr.core.db import get_session
    from distr.core.db.workflow import DevelopmentWorkItem
    from distr.core.secret_redaction import redact_stop_report
    from distr.core.workflow.run_control import publish_incomplete

    with get_session() as db:
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=int(chat_id)).first()
        ticket_id = item.local_ticket_id if item else None
    state = str(report.get("run_status") or "failed")
    is_user_interrupt = state in {"interrupted", "cancelled"}
    safe = redact_stop_report({
        **report,
        "chat_id": chat_id,
        "ticket_id": ticket_id,
        "state": state,
        "reason": (
            "The turn was interrupted before completion."
            if is_user_interrupt
            else "The provider stopped before completion."
        ),
        "stopped_at": datetime.now(timezone.utc).isoformat(),
    })
    if is_user_interrupt:
        create_event(
            int(chat_id),
            "turn_cancelled",
            turn_id=turn_id,
            status="cancelled",
            title="Interrupted",
            summary="Stopped because the turn was interrupted.",
            metadata=safe,
        )
    else:
        create_event(
            int(chat_id),
            "turn_failed",
            turn_id=turn_id,
            status="failed",
            title="Provider run incomplete",
            summary=f"Run INCOMPLETE ({safe['run_status']}).",
            metadata=safe,
        )
    if ticket_id:
        publish_incomplete(safe)
    return safe


def record_round_limit(chat_id, rounds, pending_tools, *, turn_id=None, watch=None):
    """Persist the terminal state before the provider sends its user-facing notice."""
    notice = round_cap_notice(rounds, pending_tools)
    if chat_id:
        try:
            report = watch.incomplete("round_limit", time.monotonic()) if watch else {
                    "outcome": "INCOMPLETE", "run_status": "round_limit", "last_tool": None,
                    "last_file": None, "last_test": None, "elapsed_seconds": None,
                    "round_count": {"used": rounds, "max": rounds}}
            record_provider_stop(chat_id, report, turn_id=turn_id)
        except Exception:
            logger.exception("Could not persist the round limit for chat %s", chat_id)
    return notice


def observe_tool_calls(guard: ReadLoopGuard, tool_calls: list[Any] | None) -> str:
    """Feed one round of OpenAI/Ollama-shaped tool calls; return the strongest verdict."""
    verdict = ""
    for call in tool_calls or []:
        function = (call.get("function") if isinstance(call, dict) else None) or {}
        raw = function.get("arguments")
        if isinstance(raw, dict):
            args = raw
        else:
            try:
                args = json.loads(raw or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {}
        outcome = guard.observe(str(function.get("name") or ""), args if isinstance(args, dict) else {})
        if outcome == "stop" or (outcome == "nudge" and verdict != "stop"):
            verdict = outcome
    return verdict


def stop_instruction(guard: ReadLoopGuard) -> str:
    return (
        "[LOOP GUARD] Tools are now off for this message because " + guard.reason + ". "
        "Answer the user now with what you found, say plainly that you stopped looking "
        "because you were going in circles, and ask what to focus on."
    )


def silent_budget_instruction(guard: ReadLoopGuard) -> str:
    return (
        "[SILENT WORK BUDGET] Tools are paused for this voice turn because " + guard.reason + ". "
        "Speak up now in 1-2 short sentences: share anything useful you already found, and either "
        "ask one crisp clarifying question or offer to continue searching in the background."
    )


def observe_tool_results(
    guard: ReadLoopGuard,
    messages: list[dict[str, Any]] | None,
    *,
    last_n: int = 4,
    now_monotonic: float | None = None,
) -> str:
    """Inspect recent tool result messages for information gain and silent budget."""
    verdict = ""
    tool_msgs = [
        m for m in (messages or [])[-max(1, last_n * 2):]
        if isinstance(m, dict) and m.get("role") == "tool"
    ][-max(1, last_n):]
    for msg in tool_msgs:
        content = str(msg.get("content") or "")
        name = str(msg.get("name") or msg.get("tool_call_id") or "tool")
        low = content.lower()
        is_err = low.startswith("error:") or "traceback (most recent call last)" in low or '"error":' in low[:160]
        outcome = guard.observe_result(name, content, is_error=is_err)
        if outcome == "stop":
            return "stop"
    budget_verdict = guard.check_silent_budget(now_monotonic=now_monotonic)
    if budget_verdict:
        return budget_verdict
    return verdict


def log_skipped_tool(chat_id: Any, tool_name: str, arguments: Any, reason: str, guard: str, event_queue: Any = None) -> None:
    """Record a tool call that a guard skipped, so the event log shows every call."""
    try:
        from distr.core.agent.services.llm.tool_execution_policy import sanitized_tool_arguments
        from distr.core.agent.tool_audit import record_tool_execution

        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (json.JSONDecodeError, TypeError):
                arguments = {}
        record_tool_execution(
            chat_id,
            str(tool_name or "unknown_tool"),
            str(reason),
            "failed",
            event_queue=event_queue,
            metadata={
                "arguments": sanitized_tool_arguments(arguments if isinstance(arguments, dict) else {}),
                "skipped_by": guard,
            },
        )
    except Exception:
        import logging

        logging.getLogger(__name__).debug("Could not log skipped tool %s", tool_name, exc_info=True)


_READ_COMMAND_RE = __import__("re").compile(
    r"^\s*(?:cd\s+\S+\s*&&\s*)?(?:cat|rg|grep|egrep|ls|find|fd|head|tail|wc|tree|stat|file|less|"
    r"sed\s+-n|awk|git\s+(?:status|log|diff|show|grep|ls-files|blame)|nl|du)\b"
)
_HARNESS_WRITE_TOOLS = {"apply_patch", "edit", "write", "write_file", "replace_text", "multiedit", "str_replace", "create_file"}


def is_harness_read(tool_name: str, details: dict[str, Any] | None = None) -> bool | None:
    """Classify a Development harness tool event. None = not a tool we count."""
    name = str(tool_name or "").strip().lower()
    details = details or {}
    if not name or name in {
        "development_agent",
        "cursor_agent",
        "review_agent",
        "model_progress",
        "context_compaction",
        "update_steps",
        "update_plan",
        "todowrite",
        "todo_write",
        "write_todos",
    }:
        return None
    if name in _HARNESS_WRITE_TOOLS:
        return False
    if name in {"run_command", "bash", "shell", "command"}:
        command = str(details.get("command") or "")
        return bool(command) and bool(_READ_COMMAND_RE.match(command))
    return is_read_call(name, {})
