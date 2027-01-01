"""KV-Cache-First Prompt Compiler & Domain Tool Dispatcher Helpers (WS-1).

Guarantees byte-identical ``tools -> system`` prompt prefixes across turns for
Anthropic, OpenAI, OpenRouter, Gemini, Groq, and local Ollama/MLX by:
1. Binding a deterministic, sorted Frozen Core Tool Set (~13 tools including
   ``call_domain_tool``) as the top-level provider ``tools`` schema list.
2. Keeping ``system`` strictly equal to ``static_prefix`` (zero dynamic desktop,
   timestamp, reflection, or brevity mutations in the system message).
3. Moving ``dynamic_suffix``, response-style brevity overrides, and retrieved
   domain-tool parameter hints into a trailing ``<turn_context>`` block attached
   solely to a request-local copy of the latest user message.
4. Transparently unwrapping ``call_domain_tool(tool_name, arguments)`` back into
   the target domain tool before safety guards, loop guards, audit logging, and
   execution.
"""

from __future__ import annotations

import copy
from datetime import datetime
import hashlib
import json
import os
from typing import Any, Callable, Iterable, Sequence

from distr.core.agent.services.llm.tool_format import convert_tools_to_openai_format
from distr.core.agent.tool_retriever import ALWAYS_ON_NAMES

FROZEN_CORE_TOOL_NAMES: frozenset[str] = frozenset(ALWAYS_ON_NAMES) | frozenset(
    {
        "base_jump_act",
        "call_domain_tool",
        "request_tool",
    }
)

# Live questions need a first-class lookup tool. Frozen KV mode otherwise
# exposes only the core dispatcher set, and smaller models often skip hints.
LIVE_LOOKUP_PROVIDER_TOOL_NAMES: tuple[str, ...] = ("web_search",)

_TURN_CONTEXT_OPEN = "<turn_context>"
_TURN_CONTEXT_CLOSE = "</turn_context>"


def is_kv_frozen_tools_enabled(service: Any) -> bool:
    """Return True when frozen KV tool prefix mode is active for *service*.

    Requires ``call_domain_tool`` to be present in ``service._tools_dict`` so
    lightweight unit-test stubs without ``CallDomainTool`` preserve direct
    schema tests unchanged.
    """
    flag = os.getenv("DECISIONS_KV_FROZEN_TOOLS", "true").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    tools_dict = getattr(service, "_tools_dict", None)
    return isinstance(tools_dict, dict) and "call_domain_tool" in tools_dict


def is_kv_static_system_enabled() -> bool:
    flag = os.getenv("DECISIONS_KV_STATIC_SYSTEM", "true").strip().lower()
    return flag not in {"0", "false", "no", "off"}


def compact_tool_schema_line(openai_schema: dict[str, Any]) -> str:
    """Format one OpenAI tool schema into a compact, high-signal hint line."""
    fn = openai_schema.get("function") if "function" in openai_schema else openai_schema
    if not isinstance(fn, dict):
        return ""
    name = str(fn.get("name") or "").strip()
    if not name:
        return ""
    desc = " ".join(str(fn.get("description") or "").strip().split())
    if len(desc) > 200:
        desc = desc[:197].rstrip() + "..."
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    required = set(params.get("required") or ())

    arg_parts: list[str] = []
    for pname in sorted(props.keys()):
        pinfo = props[pname] if isinstance(props[pname], dict) else {}
        ptype = str(pinfo.get("type") or "string")
        enum_vals = pinfo.get("enum")
        if isinstance(enum_vals, list) and enum_vals and len(enum_vals) <= 8:
            enum_str = "|".join(str(v) for v in enum_vals)
            type_repr = f"{ptype}[{enum_str}]"
        else:
            type_repr = ptype
        req_mark = "*" if pname in required else ""
        arg_parts.append(f"{pname}{req_mark}: {type_repr}")

    sig = ", ".join(arg_parts) if arg_parts else "no required args"
    return f"- {name}({sig}): {desc}"


def format_single_tool_hint(tool: Any) -> str:
    """Render a single tool object's compact signature for ``request_tool`` results or hints."""
    schemas = convert_tools_to_openai_format([tool])
    if not schemas:
        return f"- {getattr(tool, 'name', 'unknown')}"
    return compact_tool_schema_line(schemas[0])


def build_domain_tool_hints_block(domain_tools: Sequence[Any]) -> str:
    """Render retrieved non-core domain tools into a deterministic hint block."""
    if not domain_tools:
        return ""
    ordered = sorted(
        domain_tools,
        key=lambda t: str(getattr(t, "name", "") or ""),
    )
    schemas = convert_tools_to_openai_format(ordered)
    lines = [compact_tool_schema_line(s) for s in schemas]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    header = (
        "[Active domain tools for this turn - invoke via "
        'call_domain_tool(tool_name="<name>", arguments={...}); * = required]'
    )
    return header + "\n" + "\n".join(lines)


def select_frozen_and_hinted_tools(
    service: Any,
    user_message: str,
) -> tuple[list[Any], list[Any], list[Any]]:
    """Partition tools into ``(frozen_core_tools, hinted_domain_tools, all_effective_tools)``."""
    tools_dict: dict[str, Any] = getattr(service, "_tools_dict", {}) or {}
    frozen_core = sorted(
        (
            tools_dict[name]
            for name in FROZEN_CORE_TOOL_NAMES
            if name in tools_dict and tools_dict[name] is not None
        ),
        key=lambda t: str(getattr(t, "name", "") or ""),
    )
    frozen_names = {t.name for t in frozen_core}

    filtered = list(service._get_filtered_tools(user_message) or [])
    cap_fn = getattr(service, "_cap_provider_tools", None)
    if callable(cap_fn):
        filtered = list(cap_fn(filtered, user_message) or [])

    seen_hinted: set[str] = set()
    hinted_domain: list[Any] = []
    for tool in filtered:
        tname = str(getattr(tool, "name", "") or "")
        if not tname or tname in frozen_names or tname in seen_hinted:
            continue
        seen_hinted.add(tname)
        hinted_domain.append(tool)

    # Include any session-sticky tools unlocked via request_tool or build_tool
    for sname in sorted(getattr(service, "_sticky_tool_names", set()) or ()):
        if sname not in frozen_names and sname not in seen_hinted and sname in tools_dict:
            seen_hinted.add(sname)
            hinted_domain.append(tools_dict[sname])

    all_effective = list(frozen_core) + list(hinted_domain)
    return frozen_core, hinted_domain, all_effective


def include_live_lookup_provider_tools(
    provider_tools: Sequence[Any] | None,
    tools_dict: dict[str, Any] | None,
    user_message: str,
) -> list[Any]:
    """Expose ``web_search`` directly when the turn asks for live information.

    Frozen-core turns otherwise keep lookup tools behind ``call_domain_tool``.
    Promoting the lookup tool for these questions lets the model call it
    without changing the default 13-tool prefix on ordinary turns.
    """
    tools = list(provider_tools or [])
    try:
        from distr.core.agent.tool_intents import is_live_lookup_request
    except Exception:
        return tools
    if not is_live_lookup_request(user_message):
        return tools
    names = {str(getattr(tool, "name", "") or "") for tool in tools}
    mapping = tools_dict or {}
    for name in LIVE_LOOKUP_PROVIDER_TOOL_NAMES:
        tool = mapping.get(name)
        if tool is None or name in names:
            continue
        tools.append(tool)
        names.add(name)
    return tools


def compute_kv_prefix_hash(
    tools_payload: Sequence[dict[str, Any]] | None,
    static_system_text: str,
) -> str:
    """Compute a deterministic SHA-256 over the tokenized prompt prefix (tools + static system)."""
    canonical_tools = json.dumps(list(tools_payload or []), sort_keys=True, ensure_ascii=True)
    digest = hashlib.sha256()
    digest.update(canonical_tools.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(str(static_system_text or "").encode("utf-8"))
    return digest.hexdigest()


def _append_turn_context_to_content(content: Any, turn_context_body: str) -> Any:
    if not turn_context_body:
        return content
    block = f"{_TURN_CONTEXT_OPEN}\n{turn_context_body}\n{_TURN_CONTEXT_CLOSE}"
    if isinstance(content, str):
        if block in content:
            return content
        return f"{content}\n\n{block}" if content else block
    if isinstance(content, list):
        cloned = [dict(part) if isinstance(part, dict) else part for part in content]
        for idx in range(len(cloned) - 1, -1, -1):
            part = cloned[idx]
            if isinstance(part, dict) and part.get("type") == "text":
                existing = str(part.get("text") or "")
                if block not in existing:
                    cloned[idx] = {
                        **part,
                        "text": f"{existing}\n\n{block}" if existing else block,
                    }
                return cloned
        cloned.append({"type": "text", "text": block})
        return cloned
    return content


def _human_daypart(hour: int) -> str:
    if 0 <= hour < 5:
        return "late night"
    if 5 <= hour < 8:
        return "early morning"
    if 8 <= hour < 12:
        return "morning"
    if 12 <= hour < 14:
        return "midday"
    if 14 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "late evening"


def _format_elapsed_gap(delta_seconds: float) -> str:
    seconds = max(0, int(delta_seconds))
    if seconds < 45:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours, rem_min = divmod(minutes, 60)
    if hours < 24:
        if rem_min:
            return f"{hours}h {rem_min}m ago"
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    if days == 1:
        return "yesterday"
    return f"{days} days ago"


def build_live_time_context(
    now: datetime | None = None,
    last_turn_at: datetime | None = None,
) -> str:
    """Build a compact, human-grounded per-turn local clock & temporal perspective block.

    Injected inside the volatile ``<turn_context>`` tail so the static system
    prompt prefix remains 100% KV-cacheable while every turn knows the exact
    local time, daypart, weekday/weekend, time remaining today, and gap since
    the previous turn.
    """
    current = now if now is not None else datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.astimezone()
    daypart = _human_daypart(current.hour)
    day_kind = "Weekend" if current.weekday() >= 5 else "Weekday"
    clock_24 = current.strftime("%H:%M")
    hour_12 = current.hour % 12 or 12
    ampm = "AM" if current.hour < 12 else "PM"
    clock_12 = f"{hour_12}:{current.minute:02d} {ampm}"
    tz_name = current.tzname() or ""
    utc_off = current.strftime("%z")
    utc_label = f"UTC{utc_off[:3]}:{utc_off[3:]}" if len(utc_off) == 5 else ""
    tz_part = f"{tz_name} / {utc_label}" if (tz_name and utc_label and tz_name != utc_label) else (tz_name or utc_label)
    mins_left = max(0, (24 * 60) - (current.hour * 60 + current.minute))
    rem_h, rem_m = divmod(mins_left, 60)
    if rem_h and rem_m:
        until_midnight = f"~{rem_h}h {rem_m}m until midnight"
    elif rem_h:
        until_midnight = f"~{rem_h}h until midnight"
    else:
        until_midnight = f"~{rem_m}m until midnight"

    lines = [
        "[Current local time]",
        f"{current.strftime('%A, %d %b %Y')}, {clock_24} ({clock_12}, {daypart}{', ' + tz_part if tz_part else ''}) · {day_kind} · {until_midnight}.",
    ]
    if last_turn_at is not None:
        prev = last_turn_at if last_turn_at.tzinfo is not None else last_turn_at.astimezone()
        gap = (current - prev).total_seconds()
        if gap >= 0:
            lines.append(f"Time since previous message: {_format_elapsed_gap(gap)}.")
    lines.append(
        "Use this naturally for time-of-day perspective, pacing, deadlines, and scheduling (do not announce the clock unless relevant)."
    )
    return "\n".join(lines)


def build_turn_context_body(*sections: str) -> str:
    cleaned = [str(s).strip() for s in sections if str(s or "").strip()]
    return "\n\n".join(cleaned)


def compile_openai_messages_for_kv_cache(
    messages: Sequence[dict[str, Any]],
    *,
    domain_tool_hints: str = "",
    brevity_instruction: str = "",
    time_context: str = "",
) -> tuple[list[dict[str, Any]], str]:
    """Freeze ``messages[0]`` to ``static_prefix`` and move volatile context to the final user turn.

    Returns ``(compiled_messages, static_system_prefix)``.
    """
    if not messages:
        return [], ""

    out = [dict(m) for m in messages]
    static_prefix = ""
    dynamic_suffix = ""

    if out and out[0].get("role") == "system":
        first = out[0]
        if is_kv_static_system_enabled() and isinstance(first.get("static_prefix"), str) and first.get("static_prefix"):
            static_prefix = first["static_prefix"]
            dynamic_suffix = str(first.get("dynamic_suffix") or "").strip()
            # Keep static_prefix accessible for OpenRouter explicit cache_control wrapping,
            # while stripping dynamic_suffix from messages[0] so the system prefix never mutates.
            out[0] = {
                "role": "system",
                "content": static_prefix,
                "static_prefix": static_prefix,
            }
        else:
            raw_content = first.get("content")
            static_prefix = raw_content if isinstance(raw_content, str) else json.dumps(raw_content, sort_keys=True)
            out[0] = {"role": "system", "content": raw_content}

    turn_ctx = build_turn_context_body(time_context, dynamic_suffix, brevity_instruction, domain_tool_hints)
    if turn_ctx:
        for idx in range(len(out) - 1, -1, -1):
            if out[idx].get("role") == "user":
                out[idx] = {
                    **out[idx],
                    "content": _append_turn_context_to_content(out[idx].get("content"), turn_ctx),
                }
                break

    return out, static_prefix


def strip_internal_system_keys(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip internal metadata keys (``static_prefix``, ``dynamic_suffix``) right before wire send."""
    if not messages:
        return []
    first = messages[0]
    if isinstance(first, dict) and ("static_prefix" in first or "dynamic_suffix" in first):
        cleaned_first = {
            k: v for k, v in first.items() if k not in {"static_prefix", "dynamic_suffix"}
        }
        return [cleaned_first, *messages[1:]]
    return list(messages)


def compile_anthropic_turn_for_kv_cache(
    system_message: dict[str, Any] | str,
    anthropic_messages: Sequence[dict[str, Any]],
    anthropic_tools: Sequence[dict[str, Any]] | None,
    *,
    domain_tool_hints: str = "",
    brevity_instruction: str = "",
    time_context: str = "",
    cache_control: dict[str, Any],
    inject_turn_context: bool = True,
) -> tuple[list[dict[str, Any]] | str, list[dict[str, Any]], list[dict[str, Any]] | None, str]:
    """Compile Anthropic ``(system, messages, tools, static_prefix)`` with 3 cache breakpoints:
    1. ``tools[-1]`` (frozen core tools)
    2. ``system[0]`` (frozen ``static_prefix`` only)
    3. ``messages[-2]`` (rolling multi-turn history breakpoint)
    """
    static_prefix = ""
    dynamic_suffix = ""
    if isinstance(system_message, dict) and system_message.get("static_prefix"):
        static_prefix = str(system_message["static_prefix"])
        dynamic_suffix = str(system_message.get("dynamic_suffix") or "").strip()
    else:
        static_prefix = (
            str(system_message.get("content") or "")
            if isinstance(system_message, dict)
            else str(system_message or "")
        )

    if static_prefix:
        if is_kv_static_system_enabled():
            cached_system: list[dict[str, Any]] | str = [
                {
                    "type": "text",
                    "text": static_prefix,
                    "cache_control": dict(cache_control),
                }
            ]
        else:
            cached_system = [
                {
                    "type": "text",
                    "text": static_prefix,
                    "cache_control": dict(cache_control),
                }
            ]
            if dynamic_suffix:
                cached_system.append({"type": "text", "text": dynamic_suffix})
    else:
        cached_system = ""

    compiled_msgs = [copy.copy(m) for m in anthropic_messages]
    if inject_turn_context:
        turn_ctx = build_turn_context_body(
            time_context,
            dynamic_suffix if is_kv_static_system_enabled() else "",
            brevity_instruction,
            domain_tool_hints,
        )
        if turn_ctx:
            for idx in range(len(compiled_msgs) - 1, -1, -1):
                if compiled_msgs[idx].get("role") == "user":
                    # Skip synthetic tool-result wrapper messages when attaching user turn context
                    raw_c = compiled_msgs[idx].get("content")
                    if isinstance(raw_c, str) and raw_c.startswith("[Tool ") and idx > 0:
                        continue
                    compiled_msgs[idx] = {
                        **compiled_msgs[idx],
                        "content": _append_turn_context_to_content(raw_c, turn_ctx),
                    }
                    break

    # Breakpoint 3: Rolling conversation history cache on messages[-2]
    if len(compiled_msgs) >= 3:
        hist_idx = len(compiled_msgs) - 2
        target_msg = dict(compiled_msgs[hist_idx])
        c_val = target_msg.get("content")
        if isinstance(c_val, str) and c_val:
            target_msg["content"] = [
                {"type": "text", "text": c_val, "cache_control": dict(cache_control)}
            ]
            compiled_msgs[hist_idx] = target_msg
        elif isinstance(c_val, list) and c_val:
            blocks = [dict(b) if isinstance(b, dict) else b for b in c_val]
            if isinstance(blocks[-1], dict):
                blocks[-1] = {**blocks[-1], "cache_control": dict(cache_control)}
                target_msg["content"] = blocks
                compiled_msgs[hist_idx] = target_msg

    cached_tools: list[dict[str, Any]] | None = None
    if anthropic_tools:
        cached_tools = sorted(
            (dict(t) for t in anthropic_tools),
            key=lambda t: str(t.get("name") or ""),
        )
        cached_tools[-1] = {**cached_tools[-1], "cache_control": dict(cache_control)}

    return cached_system, compiled_msgs, cached_tools, static_prefix


def unwrap_domain_tool_call(
    func_name: str,
    func_args: dict[str, Any] | None,
) -> tuple[str, dict[str, Any], str]:
    """Unwrap ``call_domain_tool(tool_name, arguments)`` -> ``(target_name, target_args, wire_name)``."""
    wire_name = str(func_name or "").strip()
    raw = dict(func_args or {})
    if wire_name != "call_domain_tool":
        return wire_name, raw, wire_name

    preserved_meta = {
        k: raw[k]
        for k in ("last_user_message", "is_telegram_request")
        if k in raw
    }
    target = str(
        raw.pop("tool_name", None)
        or raw.pop("name", None)
        or raw.pop("tool", None)
        or ""
    ).strip()
    inner = raw.pop("arguments", None)
    if inner is None:
        inner = raw.pop("args", None)

    if isinstance(inner, str):
        txt = inner.strip()
        if txt:
            try:
                parsed = json.loads(txt)
                inner_dict = dict(parsed) if isinstance(parsed, dict) else {"text": txt}
            except ValueError:
                inner_dict = {"text": txt}
        else:
            inner_dict = {}
    elif isinstance(inner, dict):
        inner_dict = dict(inner)
    else:
        inner_dict = {}

    for k, v in raw.items():
        if k not in preserved_meta and k not in inner_dict:
            inner_dict[k] = v

    for mk, mv in preserved_meta.items():
        inner_dict.setdefault(mk, mv)

    if not target:
        return "call_domain_tool", inner_dict, wire_name
    return target, inner_dict, wire_name


def unwrap_openai_tool_calls_view(tool_calls: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return a view of OpenAI ``tool_calls`` with ``call_domain_tool`` resolved to target names.

    Used by computer-use guards, read-loop guards, background-chain heuristics, and
    spoken pre-tool acknowledgments so policy enforcement sees the true target tool.
    """
    out: list[dict[str, Any]] = []
    for tc in tool_calls or ():
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if name != "call_domain_tool":
            out.append(tc)
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            parsed_args = raw_args
        else:
            try:
                parsed_args = json.loads(str(raw_args or "{}"))
            except (ValueError, TypeError):
                parsed_args = {}
        target_name, target_args, _ = unwrap_domain_tool_call(name, parsed_args)
        out.append(
            {
                **tc,
                "function": {
                    **fn,
                    "name": target_name,
                    "arguments": json.dumps(target_args, ensure_ascii=False),
                },
            }
        )
    return out
