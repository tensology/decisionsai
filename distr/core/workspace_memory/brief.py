"""Compile a bounded, deterministic pickup brief from durable state.

This is the brief compiler: every thread receives the same compiled artifact
instead of an unbounded handoff diary. Sections are ordered by importance and
fit into a fixed character budget; the state content digest is embedded so a
caller can cache the brief until state changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .paths import ACTIVE_FILE, HANDOFF_FILE, WORKER_HANDOFF_FILE, companion_memory_file
from .state import load_state, state_digest

DEFAULT_CHAR_BUDGET = 6000
RECENT_SESSION_BUDGET = 1500
ACTIVE_NOTES_BUDGET = 400

_EMPTY_HANDOFF_RE = re.compile(
    r"(?:# Handoff\s+)?_No handoff recorded yet\.?_(?:\s+_updated: [^\n]+_)?"
)
_EMPTY_ACTIVE_RE = re.compile(r"(?:# Active state\s+)?_No active notes\.?_(?:\s+_updated: [^\n]+_)?")

FOOTER = "_Read-only pickup. Do not change files unless the user also says to proceed._"
LINKED_KEYS = ("project_id", "board_id", "workflow_id", "run_id", "ticket_id", "step_id")


@dataclass
class Brief:
    text: str
    digest: str
    char_count: int
    included: list[str] = field(default_factory=list)
    truncated: list[str] = field(default_factory=list)


def _clip(text: str, limit: int) -> str:
    clean = " ".join((text or "").split())
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    return clean[: max(limit - 1, 1)].rstrip() + "…"


def _read_tail(path, max_chars: int) -> str:
    """Read the newest part of a text file (handoff grows by appending)."""
    if not path.is_file() or max_chars <= 0:
        return ""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    if len(raw) <= max_chars:
        return raw
    tail = raw[-max_chars:]
    # Prefer starting on a line boundary so excerpts do not begin mid-sentence.
    newline = tail.find("\n")
    if 0 <= newline <= 120:
        tail = tail[newline + 1 :]
    else:
        tail = tail.lstrip()
    return "…" + tail


def _clean_marker(text: str, marker: re.Pattern[str]) -> str:
    stripped = (text or "").strip()
    if not stripped or marker.fullmatch(stripped):
        return ""
    return stripped


def _recent_session(entity_type: str, entity_id: int | str, budget: int) -> str:
    notes_path = companion_memory_file(entity_type, entity_id, HANDOFF_FILE)  # type: ignore[arg-type]
    notes = _clean_marker(_read_tail(notes_path, budget), _EMPTY_HANDOFF_RE)
    worker = ""
    if entity_type == "projects":
        worker_path = companion_memory_file("projects", entity_id, WORKER_HANDOFF_FILE)
        worker = _read_tail(worker_path, min(budget, 700))
    if not notes and not worker:
        return ""
    combined = "\n\n".join(part for part in (notes, worker) if part)
    if len(combined) > budget:
        combined = "…" + combined[-budget:].lstrip()
    return combined


def _render_invariants(state: dict[str, Any]) -> str:
    lines = []
    for invariant in state.get("invariants", []):
        rule = _clip(invariant.get("rule", ""), 300)
        source = _clip(invariant.get("source", ""), 160)
        lines.append(f"- {rule}" + (f" (source: {source})" if source else ""))
    return "\n".join(lines)


def _render_open_work(state: dict[str, Any]) -> str:
    lines = []
    for item in state.get("open_work", []):
        prefix = f"[#{item['ticket_id']}] " if item.get("ticket_id") is not None else ""
        line = f"- {prefix}{_clip(item.get('title', ''), 240)} — {item.get('status', 'in_progress')}"
        next_action = _clip(item.get("next_action", ""), 200)
        if next_action:
            line += f" — next: {next_action}"
        claims = item.get("claims") or []
        if claims:
            line += " — evidence: " + ", ".join(_clip(c, 160) for c in claims[:4])
        lines.append(line)
    return "\n".join(lines)


def _render_decisions(state: dict[str, Any]) -> str:
    decisions = state.get("decisions", [])
    ordered = sorted(decisions, key=lambda d: str(d.get("date") or ""), reverse=True)
    lines = []
    for decision in ordered:
        prefix = f"[{decision['date']}] " if decision.get("date") else ""
        line = f"- {prefix}{_clip(decision.get('text', ''), 320)}"
        rationale = _clip(decision.get("rationale", ""), 160)
        if rationale:
            line += f" — {rationale}"
        lines.append(line)
    return "\n".join(lines)


def _render_evidence(state: dict[str, Any]) -> str:
    lines = []
    for entry in state.get("evidence", []):
        parts = [f"- {_clip(entry.get('claim', ''), 240)}: {entry.get('result', 'unknown')}"]
        command = _clip(entry.get("command", ""), 160)
        if command:
            parts.append(f"`{command}`")
        commit = _clip(entry.get("commit", ""), 40)
        if commit:
            parts.append(f"@ {commit}")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def _render_notes(state: dict[str, Any], kind: str) -> str:
    return "\n".join(f"- {_clip(note, 300)}" for note in state.get(kind, []))


def _render_linked(decisions: dict[str, Any] | None) -> str:
    if not decisions:
        return ""
    lines = [f"- {key}: {decisions[key]}" for key in LINKED_KEYS if decisions.get(key)]
    return "\n".join(lines)


def _render_active(entity_type: str, entity_id: int | str) -> str:
    path = companion_memory_file(entity_type, entity_id, ACTIVE_FILE)  # type: ignore[arg-type]
    return _read_tail(path, ACTIVE_NOTES_BUDGET)


def compile_brief(
    *,
    entity_type: str,
    entity_id: int | str,
    decisions: dict[str, Any] | None = None,
    title: str = "",
    char_budget: int = DEFAULT_CHAR_BUDGET,
    state: dict[str, Any] | None = None,
) -> Brief:
    """Compile a deterministic, bounded brief for a workspace entity."""
    state = state if state is not None else load_state(entity_type, entity_id)
    digest = state_digest(state)
    header_lines = ["# Pick up brief", ""]
    if title:
        header_lines.extend([f"## Focus: {title}", ""])
    header_lines.extend([f"_state: {digest[:12]} · updated: {state.get('updated_at', '')}_", ""])
    header = "\n".join(header_lines) + "\n"

    sections: list[tuple[str, str, int]] = [
        ("Invariants", _render_invariants(state), 0),
        ("Open work", _render_open_work(state), 0),
        ("Decisions", _render_decisions(state), 0),
        ("Evidence", _render_evidence(state), 0),
        ("Risks", _render_notes(state, "risks"), 0),
        ("Blockers", _render_notes(state, "blockers"), 0),
        ("Linked entities", _render_linked(decisions), 0),
        ("Facts", _render_notes(state, "facts"), 0),
        ("Recent session", _recent_session(entity_type, entity_id, RECENT_SESSION_BUDGET), RECENT_SESSION_BUDGET),
        ("Active notes", _clean_marker(_render_active(entity_type, entity_id), _EMPTY_ACTIVE_RE), ACTIVE_NOTES_BUDGET),
    ]

    remaining = max(int(char_budget) - len(header) - len(FOOTER) - 2, 0)
    blocks: list[str] = []
    included: list[str] = []
    truncated: list[str] = []
    for name, body, cap in sections:
        if not body.strip():
            continue
        overhead = len(f"## {name}\n\n") + 2
        allowed = remaining - overhead
        if cap:
            allowed = min(allowed, cap)
        if allowed < 40:
            truncated.append(name)
            continue
        if len(body) > allowed:
            body = body[: max(allowed - 1, 1)].rstrip() + "…"
            truncated.append(name)
        block = f"## {name}\n\n{body}\n\n"
        blocks.append(block)
        included.append(name)
        remaining -= len(block)

    text = header + "".join(blocks) + FOOTER
    return Brief(
        text=text,
        digest=digest,
        char_count=len(text),
        included=included,
        truncated=truncated,
    )


def refresh_pickup_brief(
    *,
    entity_type: str,
    entity_id: int | str,
    decisions: dict[str, Any] | None = None,
    title: str = "",
    char_budget: int = DEFAULT_CHAR_BUDGET,
) -> Brief:
    """Compile and persist the brief to memory/pickup.md, returning it."""
    from distr.core.memory.files import atomic_write_text

    brief = compile_brief(
        entity_type=entity_type,
        entity_id=entity_id,
        decisions=decisions,
        title=title,
        char_budget=char_budget,
    )
    path = companion_memory_file(entity_type, entity_id, "pickup.md")  # type: ignore[arg-type]
    atomic_write_text(path, brief.text + "\n")
    return brief
