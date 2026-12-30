"""Shared mutation safety, replay protection, and audit metadata for tools."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .reply_context import is_reply_read, remember_reply_read, reply_tool_block_reason, reply_user_instruction

_NO_ACTION_PATTERNS = (
    r"\b(?:do not|don't|dont)\s+(?:try\s+to\s+)?(?:do|change|create|make|send|write|delete|move|touch|run|execute|modify|update)\b",
    r"\b(?:do not|don't|dont)\b[^.?!]{0,80}\banything\b",
    r"\b(?:don't|do not|dont)\s+touch\b",
    r"\bno\s+more\s+(?:attempts?|changes?|actions?)\b",
    r"^\s*(?:okay[,\s]*)?stop[.!]?\s*$",
    r"\bcancel\s+that\b[^.?!]{0,80}\b(?:don't|do not|dont)\b",
)

# "Do not touch any other board" / "Do not delete anything on another board"
# are scope limits, not a global freeze.
_SCOPED_RESTRICTION_RE = re.compile(
    r"\b(?:do not|don['’]?t)\s+"
    r"(?:try\s+to\s+)?"
    r"(?:do|change|create|make|send|write|delete|move|touch|run|execute|modify|update)\s+"
    r"(?:any(?:thing)?(?:\s+on)?\s+)?"
    r"(?:any\s+)?(?:other|another)\b",
    re.IGNORECASE,
)

# Style or tone constraints ("don't make it too long", "don't write a novel") are not no-action freezes.
_STYLE_CONSTRAINT_RE = re.compile(
    r"\b(?:do not|don['’]?t)\s+"
    r"(?:make\s+(?:it|that|this|the\s+\w+)\s+(?:too\s+)?(?:long|short|formal|casual|pushy|rude|verbose|wordy|complicated|messy|weird|awkward|huge|big|small|stiff|robotic)"
    r"|write\s+(?:a\s+)?(?:novel|essay|wall\s+of\s+text|too\s+much))\b",
    re.IGNORECASE,
)

# Positive imperative verbs indicating the user IS asking to perform an action in this turn.
_POSITIVE_ACTION_RE = re.compile(
    r"(?:^|[.!?;,]\s+|\bthen\s+|\bbut\s+|\bplease\s+)"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:(?:change(?!\s+nothing\b))|create|make|draft|compose|write|update|edit|modify|set|move|copy|rename|open|close|play|pause|"
    r"send|reply|add|remove|delete|archive|merge|fix|build|run|start|toggle|turn|switch|save|upload|schedule)\b",
    re.IGNORECASE,
)

# Scoped preservation clauses when paired with a positive action ("Update the title, don't change the priority",
# "Set volume to 50%, don't touch Spotify", "Move report.pdf, don't delete the notes").
_SCOPED_PRESERVE_RE = re.compile(
    r"\b(?:do not|don['’]?t)\s+"
    r"(?:change|touch|delete|overwrite|modify|update|remove|alter|edit|send|cc|bcc)\s+"
    r"(?!anything\s*(?:[.!?,;]|$)|any\s+(?:changes?|actions?|files?)\s*(?:[.!?,;]|$)|it\b[.!?]*$|that\b[.!?]*$)"
    r"(?:the\s+|my\s+|his\s+|her\s+|their\s+|our\s+)?"
    r"[a-z0-9_'-]+(?:\s+[a-z0-9_'-]+){0,3}",
    re.IGNORECASE,
)


def _latest_user_instruction(user_text: str) -> str:
    """Use the current user request, not injected memory, RAG, or plan-step wrappers."""
    try:
        from distr.core.agent.services.llm.oracle_context import (
            USER_REQUEST_MARKER,
            strip_rag_block,
        )

        text = strip_rag_block(user_text)
        # Grounding and other prefixes can sit in front of the RAG header, so
        # startswith-based stripping misses them. Prefer the text after the
        # last explicit user-request marker when one is present.
        if isinstance(text, str) and USER_REQUEST_MARKER in text:
            text = text.rsplit(USER_REQUEST_MARKER, 1)[1]
    except Exception:
        text = user_text
    text = str(text or "")
    try:
        from distr.core.human_engagement import remote_user_reply_text

        text = remote_user_reply_text(text)
    except Exception:
        pass
    if "\n\n[Clipboard content:\n" in text:
        text = text.split("\n\n[Clipboard content:\n", 1)[0]
    if "\n\n[Active image context:" in text:
        text = text.split("\n\n[Active image context:", 1)[0]
    try:
        from distr.core.agent.plan_step import PLAN_HEADER

        marker = "\n\n" + PLAN_HEADER
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx]
        elif text.lstrip().startswith(PLAN_HEADER):
            text = ""
    except Exception:
        pass
    return text.strip()


_READ_ACTION_PREFIXES = (
    "get", "list", "read", "search", "find", "query", "check", "inspect",
    "analyze", "analyse", "show", "status", "preview", "describe", "fetch",
    "extract", "parse", "ocr", "transcribe", "verify", "validate",
    "download_status", "connection_health", "health", "auth_status", "connection", "whoami",
)

_READ_TOOL_PREFIXES = (
    "get_", "list_", "read_", "find_", "search_", "query_", "check_",
    "inspect_", "analyze_", "analyse_", "show_",
)

_READ_ONLY_TOOLS = {
    "accessibility_tree",
    "benchmark_models",
    "codex_thread_context",
    "computer_use_context",
    "developer_context",
    "document_extractor",
    "ecosystem_scan",
    "memory_read",
    "memory_search",
    "orchestrator_qualification",
    "pdf_page_extractor",
    "laya_submission_status",
    "request_tool",
    "screenshot_analyzer",
    "search_files",
    "system_info",
    "terminal_overview",
    "vision_analyzer",
    "vision_probe",
    "web_fetch",
    "web_search",
}

_MUTATION_ACTION_PREFIXES = (
    "add", "append", "apply", "archive", "cancel", "clear", "click", "convert",
    "create", "delete", "disable", "draft", "edit", "enable", "execute", "install",
    "launch", "merge", "move", "open", "pause", "play", "post", "publish", "pull", "push",
    "record", "remove", "rename", "reply", "reset", "restart", "resume", "run", "save",
    "send", "set", "spawn", "start", "stop", "switch", "type", "unarchive", "update",
    "upload", "write",
)

_MULTIPLE_MUTATION_RE = re.compile(
    r"\b(?:multiple|several|both|all|each|every|batch|bulk|two|three|four|five|six|seven|eight|nine|ten|[2-9]|\d{2,}"
    r"|a\s+couple|a\s+few|and\s+another|and\s+then|as\s+well\s+as|plus)\b"
    r"|\balso\s+(?:create|make|write|move|copy|open|close|draft|add|update|delete|send|set|archive|merge)\b"
    r"|\b(?:open|close|quit|write|create|move|copy|delete|draft|send|update|add|remove|archive|set)\s+[^,;!?]{1,45}\s+and\s+(?:also\s+|then\s+)?(?!not\b|don['’]?t\b|do\s+not\b|keep\b|leave\b)",
    re.IGNORECASE,
)

_SECRET_KEY_RE = re.compile(
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|password|passwd|secret|cookie|credential)",
    re.IGNORECASE,
)

_PRIVATE_TEXT_KEYS = {
    "body", "code", "content", "last_user_message", "prompt", "text", "transcription",
}


def no_action_requested(user_text: str) -> bool:
    """Return True only for explicit instructions not to perform side effects."""
    text = _latest_user_instruction(user_text)
    if not text:
        return False
    residual = _SCOPED_RESTRICTION_RE.sub(" ", text)
    residual = _STYLE_CONSTRAINT_RE.sub(" ", residual)
    # Strip negative clauses before checking whether a positive action request exists,
    # so "Don't delete the ticket" is never mistaken for a positive "delete" request.
    positive_probe = re.sub(r"\b(?:do not|don['’]?t|never)\s+(?:try\s+to\s+)?\w+", " ", residual, flags=re.IGNORECASE)
    if _POSITIVE_ACTION_RE.search(positive_probe):
        residual = _SCOPED_PRESERVE_RE.sub(" ", residual)
    return any(re.search(pattern, residual, re.IGNORECASE) for pattern in _NO_ACTION_PATTERNS)


def _extract_step_dict(arguments: dict[str, Any]) -> dict[str, Any]:
    raw_step = arguments.get("step")
    if isinstance(raw_step, dict):
        return raw_step
    if isinstance(raw_step, str) and raw_step.strip().startswith("{"):
        try:
            parsed = json.loads(raw_step)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _action_name(arguments: dict[str, Any]) -> str:
    for key in ("action", "operation", "command"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower().replace("-", "_").replace(" ", "_")
    step_dict = _extract_step_dict(arguments)
    if step_dict:
        for key in ("verb", "action"):
            value = step_dict.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower().replace("-", "_").replace(" ", "_")
    params = arguments.get("params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            return ""
    if isinstance(params, dict):
        return _action_name(params)
    return ""


def _starts_with_any(value: str, prefixes: tuple[str, ...]) -> bool:
    return any(value == prefix or value.startswith(prefix + "_") for prefix in prefixes)


def is_mutating_tool_call(tool_name: str, arguments: dict[str, Any] | None = None) -> bool:
    """Conservatively classify a tool call as read-only or side-effecting."""
    name = str(tool_name or "").strip().lower()
    args = arguments if isinstance(arguments, dict) else {}
    if name == "call_domain_tool":
        inner_name = str(args.get("tool_name") or "").strip().lower()
        inner_args = args.get("arguments")
        if inner_name:
            return is_mutating_tool_call(inner_name, inner_args if isinstance(inner_args, dict) else {})
    if name == "file_operations":
        op = str(args.get("operation") or args.get("action") or "").strip().lower()
        if op in {"read", "list", "find", "search", "stat", "exists"}:
            return False
        if op:
            return True
    if name == "execute_code" and isinstance(args.get("code"), str):
        from distr.core.files.safety import FileOperationSafety, OperationType

        operation = FileOperationSafety.classify_operation(
            args["code"],
            str(args.get("description") or ""),
        )
        return operation != OperationType.READ_ONLY
    if name == "base_jump_act":
        step_verb = _action_name(args)
        if step_verb in {"check", "verify", "find", "locate", "inspect", "wait"}:
            return False
        return True
    action = _action_name(args)
    if action:
        if is_reply_read(name, action) or _starts_with_any(action, _READ_ACTION_PREFIXES):
            return False
        if _starts_with_any(action, _MUTATION_ACTION_PREFIXES):
            return True
    if name in _READ_ONLY_TOOLS or name.startswith(_READ_TOOL_PREFIXES):
        return False
    if _starts_with_any(name, _MUTATION_ACTION_PREFIXES):
        return True
    # Unknown tools are treated as side-effecting at the explicit no-action boundary.
    return True


def _turn_key(owner: Any, user_text: str) -> tuple[Any, int, str]:
    chat_id = None
    manager = getattr(owner, "chat_manager", None)
    if manager:
        try:
            chat_id = manager.get_current_chat()
        except Exception:
            chat_id = None
    messages = getattr(owner, "_messages", None) or []
    user_count = sum(1 for message in messages if message.get("role") == "user")
    return chat_id, user_count, str(user_text or "")


_PRECONDITION_SCOPED_TOOLS = frozenset({
    "base_jump_act",
    "focus_window",
    "launch_app",
    "open_window",
    "click_element_by_id",
    "mouse_actions",
    "type_text",
    "press_keys",
})


def _normalize_precondition_pair(app: Any, title: Any = "") -> str:
    app_s = str(app or "").strip().lower()
    title_s = str(title or "").strip().lower()
    if not app_s and not title_s:
        return ""
    return f"{app_s}|{title_s}"


def set_observed_precondition(
    owner: Any,
    frontmost_app: str,
    window_title: str = "",
    *,
    user_text: str = "",
) -> str:
    """Record or update the observed foreground precondition on ``owner`` for the current turn."""
    norm = _normalize_precondition_pair(frontmost_app, window_title)
    setattr(owner, "_latest_observed_precondition", norm)
    if user_text:
        st = _state(owner, _latest_user_instruction(user_text))
        st["observed_precondition"] = norm
    else:
        st = getattr(owner, "_tool_execution_policy_state", None)
        if isinstance(st, dict):
            st["observed_precondition"] = norm
    return norm


def _current_observed_precondition(owner: Any, tool_name: str, state: dict[str, Any]) -> str:
    """Resolve the active observed precondition for screen/desktop instructions."""
    name = str(tool_name or "").strip().lower()
    if name not in _PRECONDITION_SCOPED_TOOLS:
        return ""
    observer = getattr(owner, "_precondition_observer", None)
    if callable(observer):
        try:
            obs = observer()
            if isinstance(obs, dict):
                return _normalize_precondition_pair(
                    obs.get("frontmost_owner") or obs.get("actual_foreground_app") or obs.get("owner") or obs.get("app"),
                    obs.get("window_title") or obs.get("title"),
                )
            if isinstance(obs, (tuple, list)) and obs:
                return _normalize_precondition_pair(obs[0], obs[1] if len(obs) > 1 else "")
            if isinstance(obs, str):
                return obs.strip().lower()
        except Exception:
            pass
    explicit = getattr(owner, "_latest_observed_precondition", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    return str(state.get("observed_precondition") or "")


def _extract_precondition_from_tool_result(tool_name: str, arguments: dict[str, Any], result: Any) -> tuple[str, str]:
    """Extract ``(observed_precondition, refusal_next_hint)`` from a tool execution payload."""
    name = str(tool_name or "").strip().lower()
    if name not in _PRECONDITION_SCOPED_TOOLS:
        return "", ""
    raw = str(result or "").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            hint_str = ""
            rec_next = parsed.get("recommended_next_action")
            if isinstance(rec_next, dict) and rec_next.get("summary"):
                hint_str = f"Legal next action: {rec_next['summary']}"
            elif isinstance(parsed.get("next_step"), dict) and parsed["next_step"].get("reason"):
                hint_str = f"Legal next action: {parsed['next_step']['reason']}"

            dis = parsed.get("disagreement")
            if isinstance(dis, dict) and isinstance(dis.get("foreground_window"), dict):
                fg = dis["foreground_window"]
                p = _normalize_precondition_pair(fg.get("owner"), fg.get("title"))
                if p:
                    return p, hint_str
            if parsed.get("actual_foreground_app"):
                p = _normalize_precondition_pair(
                    parsed.get("actual_foreground_app"),
                    parsed.get("actual_foreground_window_title") or "",
                )
                if p:
                    return p, hint_str
            post = parsed.get("post_state")
            if isinstance(post, dict):
                readback = parsed.get("active_tab_readback")
                rb_title = (readback.get("clean_title") or readback.get("title")) if isinstance(readback, dict) else ""
                p = _normalize_precondition_pair(
                    post.get("window_owner"),
                    rb_title or post.get("window_title"),
                )
                if p:
                    return p, hint_str
    if name in {"focus_window", "launch_app", "open_window"}:
        app_sig = (
            arguments.get("app_name")
            or arguments.get("process_name")
            or arguments.get("executable")
            or arguments.get("title")
            or ""
        )
        if app_sig:
            return _normalize_precondition_pair(app_sig, ""), ""
    return "", ""


def _state(owner: Any, user_text: str) -> dict[str, Any]:
    key = _turn_key(owner, user_text)
    state = getattr(owner, "_tool_execution_policy_state", None)
    if not isinstance(state, dict) or state.get("turn_key") != key:
        state = {
            "turn_key": key,
            "fingerprints": set(),
            "scopes": set(),
            "refused_fingerprints": set(),
            "refused_hints": {},
            "observed_precondition": "",
        }
        setattr(owner, "_tool_execution_policy_state", state)
    return state


def _canonical_arguments(arguments: dict[str, Any]) -> str:
    clean = {
        key: value
        for key, value in (arguments or {}).items()
        if key not in {"is_telegram_request", "last_user_message"}
    }
    try:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return repr(clean)


def _mutation_keys(tool_name: str, arguments: dict[str, Any], *, precondition: str = "") -> tuple[str, str]:
    name = str(tool_name or "").strip().lower()
    action = _action_name(arguments) or name
    if name == "base_jump_act":
        step_dict = _extract_step_dict(arguments)
        step_verb = (action if action != name else str(step_dict.get("verb") or "click")).strip().lower()
        if step_verb == "select_browser_tab":
            step_verb = "activate_browser_tab"
        target_sig = (
            str(
                step_dict.get("ref_id")
                or step_dict.get("match")
                or step_dict.get("target_query")
                or step_dict.get("target")
                or step_dict.get("url")
                or step_dict.get("keys")
                or step_dict.get("expected_window_owner")
                or ""
            )
            .strip()
            .lower()
        )
        base_scope = f"{name}:{step_verb}:{target_sig}" if target_sig else f"{name}:{step_verb}"
    elif name in {"focus_window", "launch_app", "open_window"}:
        app_sig = (
            str(
                arguments.get("app_name")
                or arguments.get("process_name")
                or arguments.get("executable")
                or arguments.get("title")
                or arguments.get("text")
                or ""
            )
            .strip()
            .lower()
        )
        base_scope = f"{name}:{action}:{app_sig}" if app_sig else f"{name}:{action}"
    else:
        base_scope = f"{name}:{action}"
    precond_suffix = f"@precond={precondition}" if precondition else ""
    scope = f"{base_scope}{precond_suffix}"
    payload = f"{scope}:{_canonical_arguments(arguments)}".encode("utf-8", errors="replace")
    return scope, hashlib.sha256(payload).hexdigest()


def _legal_next_action_hint(tool_name: str, arguments: dict[str, Any]) -> str:
    """Return an explicit legal next action so a blocked caller is never left stranded."""
    name = str(tool_name or "").strip().lower()
    if name == "base_jump_act":
        step_dict = _extract_step_dict(arguments)
        verb = str(step_dict.get("verb") or _action_name(arguments) or "click").strip().lower()
        return (
            f"Legal next action: if '{verb}' already achieved the goal, answer the user now; "
            "if you need to confirm screen state, call base_jump_act with step={'verb': 'check', 'text': '<question>'}; "
            "or if another step remains in a multi-step flow, issue base_jump_act on the next distinct verb or target."
        )
    if name in {"focus_window", "launch_app", "open_window"}:
        return (
            "Legal next action: the target app/window was already focused or launched in this turn; "
            "proceed to the in-window action via base_jump_act (for example select_browser_tab or click) "
            "or verify state with a read-only check."
        )
    return (
        "Legal next action: use the result from the earlier call to answer the user, "
        "run a read-only list/get/check tool to verify state, or act on a distinct target if more work was requested."
    )


NEW_CHAT_BLOCK_REASON = (
    "Blocked: the assistant never starts a new agent conversation while handling an instruction. New conversations come "
    "only from the user's action in Agents. Finish one-shot actions in the active conversation; send "
    "project work to the current or named project's Development thread with development_control "
    "(send_instruction for an existing thread, create_thread for a new one)."
)

_NEW_CHAT_PAGES = {"new agent", "create agent", "new agent conversation", "new chat", "new conversation", "new_chat", "new-chat", "fresh chat"}


def is_new_chat_tool_call(tool_name: str, arguments: dict[str, Any] | None = None) -> bool:
    """True for any tool call whose effect is spawning a new Oracle chat."""
    name = str(tool_name or "").strip().lower()
    args = arguments if isinstance(arguments, dict) else {}
    if name in {"new_agent_conversation", "new_chat", "start_new_chat", "create_chat"}:
        return True
    if name == "open_page":
        page = str(args.get("page") or args.get("page_name") or "").strip().lower()
        return page in _NEW_CHAT_PAGES
    return False


_IDE_WRITE_ACTIONS = {"prompt", "amend", "create", "new", "start", "send"}
_IDE_NAMED_RE = re.compile(r"\b(?:codex|cursor|ide)\b", re.IGNORECASE)

IDE_MISROUTE_REASON = (
    "Blocked: project work goes to a DecisionsAI Development thread, not an external IDE chat. "
    "Use development_control: send_instruction with the current or named project's thread_id "
    "(list_threads to find it), or create_thread with that project. Use ide_thread prompt/amend only "
    "when the user explicitly asks for Codex, Cursor or an IDE chat."
)


def ide_thread_misroute_reason(
    tool_name: str,
    arguments: dict[str, Any] | None,
    user_text: str,
    owner: Any = None,
) -> str:
    """routee2e 2026-10-22: 'in the DecisionsAI project, add a TODO...' went to ide_thread and spawned
    a 'Codex IDE: DecisionsAI' chat instead of Development thread 1746."""
    if str(tool_name or "").strip().lower() != "ide_thread":
        return ""
    args = arguments if isinstance(arguments, dict) else {}
    if _action_name(args) not in _IDE_WRITE_ACTIONS:
        return ""
    if not str(user_text or "").strip() or _IDE_NAMED_RE.search(str(user_text)):
        return ""
    # Allow follow-up prompts/amendments in a conversation already focused on a Codex/Cursor/IDE thread.
    if owner is not None:
        recent_users = [
            str(m.get("content") or "")
            for m in (getattr(owner, "_messages", None) or [])
            if m.get("role") == "user"
        ][-3:]
        if any(_IDE_NAMED_RE.search(msg) for msg in recent_users):
            return ""
    return IDE_MISROUTE_REASON + development_redirect_hint(args, user_text)


def development_redirect_hint(args: dict[str, Any], user_text: str) -> str:
    """refusal2 2026-10-22: name the exact development_control call so the model retries instead
    of telling the user 'thread controls aren't available'. Best effort, never raises."""
    instruction = str(args.get("amendment") or args.get("instruction") or user_text or "").strip()
    call: dict[str, Any] = {"action": "create_thread", "instruction": instruction}
    try:
        from distr.core.workflow.oracle_routing_rule import existing_project_thread_id, resolve_named_project

        project_id = None
        for source in (args.get("project"), user_text):
            project_id = resolve_named_project(str(source or ""))
            if project_id is not None:
                break
        if project_id is None and str(args.get("project_id") or "").isdigit():
            project_id = int(args["project_id"])
        thread_id = existing_project_thread_id(project_id) if project_id is not None else None
        if thread_id:
            call = {"action": "send_instruction", "thread_id": thread_id, "instruction": instruction}
        elif project_id is not None:
            call["project_id"] = project_id
    except Exception:
        pass
    return (
        " This is a redirect, not an outage: thread controls ARE available. Call development_control now with "
        + json.dumps(call)
        + " and do not tell the user the tools are unavailable."
    )


def _recent_ticket_creation_authorized(owner: Any, user_text: str) -> bool:
    """Allow short affirmative follow-ups only when the preceding exchange asked to create a ticket."""
    if owner is None or not user_text:
        return False
    words = user_text.split()
    if len(words) > 10:
        return False
    try:
        from distr.core.agent.side_effect_confirmation import is_affirmative
        from distr.core.agent.tool_intents import is_workflow_follow_up

        follow_up = is_affirmative(user_text) or is_workflow_follow_up(user_text)
    except Exception:
        follow_up = False
    if not follow_up:
        return False

    from distr.core.agent.ticket_intent import (
        has_explicit_ticket_creation_intent,
        is_readonly_ticket_payload,
    )

    messages = getattr(owner, "_messages", None) or []
    recent_texts: list[str] = []
    for msg in messages:
        if msg.get("role") not in {"user", "assistant"}:
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            recent_texts.append(_latest_user_instruction(content))
    if recent_texts and recent_texts[-1].strip() == user_text.strip():
        recent_texts = recent_texts[:-1]

    for prev_text in reversed(recent_texts[-4:]):
        if has_explicit_ticket_creation_intent(prev_text):
            return True
        if is_readonly_ticket_payload(text=prev_text) or re.search(
            r"\b(?:list|show|read|fetch)\b.{0,40}\b(?:tickets?|cards?|issues?|boards?)\b",
            prev_text,
            re.IGNORECASE,
        ):
            return False
    return False


_TICKET_CREATION_TOOLS = {
    "create_project_ticket",
    "create_cursor_ticket",
    "create_ticket_and_open_project",
}

_LIST_TICKETS_REDIRECT = (
    "For listing or inspecting tickets, call create_ticket with action='list_jira_tickets', "
    "action='list_trello_tickets', action='list_tickets', or action='list_boards' instead."
)


def ticket_creation_block_reason(
    owner: Any,
    tool_name: str,
    arguments: dict[str, Any] | None,
    user_text: str,
) -> str:
    """Block unrequested or read-only ticket creation (e.g. 'List Jira tickets')."""
    name = str(tool_name or "").strip().lower()
    args = arguments if isinstance(arguments, dict) else {}
    action = _action_name(args)
    is_creation_call = name in _TICKET_CREATION_TOOLS or (
        name == "create_ticket" and action in {"", "create_ticket", "create_ticket_batch"}
    )
    if not is_creation_call:
        return ""

    from distr.core.agent.ticket_intent import (
        has_explicit_ticket_creation_intent,
        is_readonly_ticket_payload,
    )

    # Layer A: Reject payloads that literally describe a read-only listing/inspection task.
    if is_readonly_ticket_payload(
        title=str(args.get("title") or ""),
        text=str(args.get("text") or ""),
        instruction=str(args.get("instruction") or ""),
        description=str(args.get("description") or ""),
    ):
        return (
            "Blocked wrong-domain ticket creation: this payload is a read-only request to list or "
            f"inspect tickets, not a work item to create. {_LIST_TICKETS_REDIRECT}"
        )
    batch_items = args.get("tickets")
    if name == "create_ticket" and action == "create_ticket_batch" and isinstance(batch_items, list):
        for item in batch_items:
            if isinstance(item, dict) and is_readonly_ticket_payload(
                title=str(item.get("title") or ""),
                text=str(item.get("text") or ""),
                instruction=str(item.get("instruction") or ""),
                description=str(item.get("description") or ""),
            ):
                return (
                    "Blocked wrong-domain ticket creation: a batch item is a read-only listing "
                    f"request, not a work item to create. {_LIST_TICKETS_REDIRECT}"
                )

    # Layer B: Require explicit ticket creation intent from the user (or direct follow-up).
    if getattr(owner, "_is_automation_turn", False):
        return ""
    cleaned_user = str(user_text or "").strip()
    if not cleaned_user:
        return ""
    if name == "create_ticket" and not any(
        str(args.get(k) or "").strip() for k in ("title", "description", "tickets")
    ) and re.search(
        r"\b(?:list|show|read|fetch|get|view)\b.{0,60}\b(?:tickets?|cards?|issues?|boards?)\b",
        str(args.get("text") or cleaned_user),
        re.IGNORECASE,
    ):
        # Plain read/list phrasing routed with default action='create_ticket': let KanbanTicketTool auto-route it.
        return ""
    if is_readonly_ticket_payload(text=cleaned_user) and not has_explicit_ticket_creation_intent(cleaned_user):
        return (
            "Blocked unrequested ticket creation: the user asked to list or inspect tickets, not to "
            f"create one. {_LIST_TICKETS_REDIRECT}"
        )
    if has_explicit_ticket_creation_intent(cleaned_user):
        return ""
    if _recent_ticket_creation_authorized(owner, cleaned_user):
        return ""
    return (
        "Blocked unrequested ticket creation: the user did not ask to create a ticket. "
        f"{_LIST_TICKETS_REDIRECT} Only create a ticket when the user explicitly asks to create one."
    )


def _unwrap_domain_envelope(
    tool_name: str,
    arguments: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    """Resolve call_domain_tool(tool_name, arguments) to the real tool and args.

    Guards key mutations by tool/action scope, so an envelope call must be
    classified as its inner tool. Otherwise a clipboard copy and a later
    save_audio call both look like 'call_domain_tool' and the second is blocked
    as a repeated mutation.
    """
    args = arguments if isinstance(arguments, dict) else {}
    name = str(tool_name or "").strip().lower()
    if name != "call_domain_tool":
        return tool_name, args
    try:
        from distr.core.agent.services.llm.kv_prompt_compiler import unwrap_domain_tool_call

        target, inner, _wire = unwrap_domain_tool_call(tool_name, args)
        if target and str(target).strip().lower() != "call_domain_tool":
            return target, inner
    except Exception:
        logger.debug("Could not unwrap call_domain_tool envelope", exc_info=True)
    return tool_name, args


def tool_execution_block_reason(
    owner: Any,
    tool_name: str,
    arguments: dict[str, Any] | None,
    user_text: str,
) -> str:
    """Block forbidden mutations and successful mutation replays within one user turn."""
    try:
        from distr.core.chat_approvals import set_approval_surface

        set_approval_surface("telegram" if getattr(owner, "_is_telegram_request", False) else "web")
    except Exception:
        pass
    tool_name, args = _unwrap_domain_envelope(tool_name, arguments)
    # Hard guard (2026-10-22): instructions never spawn chats, whatever the wording.
    if is_new_chat_tool_call(tool_name, args):
        return NEW_CHAT_BLOCK_REASON
    user_text = _latest_user_instruction(user_text)
    ide_reason = ide_thread_misroute_reason(tool_name, args, user_text, owner=owner)
    if ide_reason:
        return ide_reason
    name = str(tool_name or "").strip().lower()
    action = _action_name(args)
    if name in {"text_editing", "file_operations"} and action in {"delete", "force_delete"}:
        from distr.core.agent.tool_relevance import mail_delete_request

        if mail_delete_request(user_text):
            return (
                "Blocked mailbox delete through a desktop editing tool. "
                "Identify the exact email and use its mailbox connector. For Mailshot, use tensology_workspace delete_mail."
            )
    reply_reason = reply_tool_block_reason(owner, name, action, args, user_text)
    if reply_reason:
        return reply_reason
    ticket_reason = ticket_creation_block_reason(owner, tool_name, args, user_text)
    if ticket_reason:
        return ticket_reason
    if not is_mutating_tool_call(tool_name, args):
        return ""
    if no_action_requested(reply_user_instruction(name, action, user_text)):
        return (
            "Blocked mutation because the latest user instruction explicitly said not to act. "
            "Respond with diagnosis or read-only inspection only."
        )
    from distr.core.agent.side_effect_confirmation import confirmation_block_reason

    confirm_reason = confirmation_block_reason(owner, tool_name, args, user_text)
    if confirm_reason:
        return confirm_reason
    state = _state(owner, user_text)
    state = _state(owner, user_text)
    cur_precond = _current_observed_precondition(owner, tool_name, state)
    scope, fingerprint = _mutation_keys(tool_name, args, precondition=cur_precond)
    next_hint = _legal_next_action_hint(tool_name, args)
    if fingerprint in state.get("refused_fingerprints", set()):
        ref_hint = state.get("refused_hints", {}).get(fingerprint) or next_hint
        return (
            "Blocked duplicate mutation against unchanged precondition: this exact tool call was already refused "
            f"under the same foreground state ({cur_precond or 'unchanged'}). "
            + ref_hint
        )
    if fingerprint in state["fingerprints"]:
        return (
            "Blocked duplicate mutation: this exact tool call already succeeded in the current user turn. "
            + next_hint
        )
    if scope in state["scopes"] and not _MULTIPLE_MUTATION_RE.search(str(user_text or "")):
        return (
            "Blocked repeated mutation: this tool action already succeeded in the current user turn. "
            "Use its result instead of creating another side effect. "
            + next_hint
        )
    return ""


def _is_unsuccessful_tool_result(tool_name: str, result: Any) -> bool:
    """Return True when ``result`` represents an error, refusal, interrupt, or unverified actuator outcome."""
    name = str(tool_name or "").strip().lower()
    raw = str(result or "").strip()
    low = raw.lower()
    if not low or low.startswith(("error", "failed", "blocked", "skipped", "stopped", "refused")):
        return True
    if "needs its original request confirmed" in low or "review its result before retrying" in low:
        return True
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("ok") is False or parsed.get("rpc_ok") is False:
                return True
            if parsed.get("acted") is False:
                return True
            st = str(parsed.get("status") or "").strip().lower()
            if st.startswith(("refused_", "interrupted", "error", "blocked")) or st in ("unverified", "vision_unavailable"):
                return True
            if name == "base_jump_act" and st == "acted_unverified":
                return True
    return False


def remember_successful_tool_call(
    owner: Any,
    tool_name: str,
    arguments: dict[str, Any] | None,
    user_text: str,
    result: Any,
) -> None:
    """Remember successful mutations keyed on instruction + observed precondition."""
    tool_name, args = _unwrap_domain_envelope(tool_name, arguments)
    latest_user = _latest_user_instruction(user_text)
    remember_reply_read(
        owner, str(tool_name or "").strip().lower(), _action_name(args), args,
        latest_user, result,
    )
    state = _state(owner, latest_user)
    obs_precond, ref_hint = _extract_precondition_from_tool_result(tool_name, args, result)
    if _is_unsuccessful_tool_result(tool_name, result):
        if obs_precond:
            state["observed_precondition"] = obs_precond
            setattr(owner, "_latest_observed_precondition", obs_precond)
            if is_mutating_tool_call(tool_name, args):
                _, ref_fp = _mutation_keys(tool_name, args, precondition=obs_precond)
                state.setdefault("refused_fingerprints", set()).add(ref_fp)
                if ref_hint:
                    state.setdefault("refused_hints", {})[ref_fp] = ref_hint
        return
    if obs_precond:
        state["observed_precondition"] = obs_precond
        setattr(owner, "_latest_observed_precondition", obs_precond)
    eff_precond = _current_observed_precondition(owner, tool_name, state)
    scope, fingerprint = _mutation_keys(tool_name, args, precondition=eff_precond)
    if not is_mutating_tool_call(tool_name, args):
        return
    state["scopes"].add(scope)
    state["fingerprints"].add(fingerprint)


def sanitized_tool_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Return bounded, secret-safe arguments for the durable action log."""
    def clean(value: Any, key: str = "") -> Any:
        if _SECRET_KEY_RE.search(key):
            return "<redacted>"
        if key in _PRIVATE_TEXT_KEYS:
            return f"<redacted {len(str(value or ''))} chars>"
        if isinstance(value, dict):
            return {str(k): clean(v, str(k).lower()) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(item, key) for item in value[:100]]
        if isinstance(value, str):
            return value if len(value) <= 800 else value[:800] + "..."
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return str(value)[:800]

    return clean(arguments if isinstance(arguments, dict) else {})
