"""Pre-Flight Acceptance Compiler (Stage F1 - Trust Axis).

Compiles a raw incoming proposal (email, WhatsApp, Jira, Telegram) into a locked,
machine-checkable Acceptance Contract before a single line of code is written.
If the proposal is critically ambiguous, flags one surgical clarifying question
so the agent never burns 20 minutes building the wrong thing.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

_VAGUE_TARGET_RE = re.compile(
    r"^\s*(?:please\s+)?(?:fix|update|check|sort\s+out|handle|do|look\s+at)\s+"
    r"(?:it|this|that|the\s+thing|the\s+issue|the\s+stuff|everything)\s*[.!?]*\s*$",
    re.I,
)
_FILE_HINT_RE = re.compile(r"\b[\w./-]+\.(?:py|js|ts|tsx|html|css|json|sql|yml|yaml|md)\b")
_ENDPOINT_RE = re.compile(r"(?:^|\s)(/[a-zA-Z0-9_./:-]{2,})")
_FORBIDDEN_HINT_RE = re.compile(
    r"(?:do\s+not|don't|never)\s+(?:touch|edit|modify|change|push|deploy)\s+([^\n.,;]+)",
    re.I,
)


@dataclass(frozen=True)
class AcceptanceContract:
    work_item_id: str
    source_channel: str
    assertions: tuple[str, ...]
    target_hints: tuple[str, ...] = ()
    forbidden_paths: tuple[str, ...] = (".env", ".git/", "~/.ssh")
    invariants: tuple[str, ...] = ()
    needs_clarification: bool = False
    clarification_question: str = ""
    contract_hash: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def compile_acceptance_contract(
    *,
    work_item_id: str,
    raw_request: str,
    source_channel: str = "telegram",
    project_invariants: list[str] | tuple[str, ...] = (),
    audit_only: bool = False,
) -> AcceptanceContract:
    """Compile an incoming request into locked acceptance assertions before execution."""
    text = str(raw_request or "").strip()
    if not text or len(text) < 12 or _VAGUE_TARGET_RE.match(text):
        question = (
            f"Before starting {work_item_id}, what exact screen, endpoint, or behavior "
            "should change, and how should I verify it is fixed?"
        )
        return AcceptanceContract(
            work_item_id=str(work_item_id),
            source_channel=str(source_channel or "telegram"),
            assertions=(),
            invariants=tuple(str(i) for i in project_invariants if str(i).strip()),
            needs_clarification=True,
            clarification_question=question,
            contract_hash=hashlib.sha256(f"{work_item_id}:ambiguous:{text}".encode("utf-8")).hexdigest()[:16],
        )

    file_hints = sorted(set(_FILE_HINT_RE.findall(text)))
    endpoints = sorted({m.group(1).rstrip(".,;:") for m in _ENDPOINT_RE.finditer(text)})
    forbidden = [".env", ".git/", "~/.ssh"]
    for match in _FORBIDDEN_HINT_RE.finditer(text):
        clause = match.group(1).strip()
        if clause and clause not in forbidden:
            forbidden.append(clause)

    assertions: list[str] = []
    if audit_only:
        assertions.append("Working tree must remain 100% clean with zero modified files (audit-only).")
        assertions.append("Report concrete root cause and file/line evidence for the reported issue.")
    else:
        assertions.append("Targeted unit/integration tests covering the requested change must pass.")
        assertions.append("No regressions or unrelated edits outside the scoped files.")

    for ep in endpoints[:3]:
        assertions.append(f"Endpoint {ep} behaves as requested without 5xx errors.")
    for path_hint in file_hints[:3]:
        assertions.append(f"Changes touching {path_hint} match the stated request.")

    for inv in project_invariants:
        clean_inv = str(inv).strip()
        if clean_inv:
            assertions.append(f"Project invariant preserved: {clean_inv}")

    payload = {
        "work_item_id": str(work_item_id),
        "assertions": assertions,
        "target_hints": file_hints + endpoints,
        "forbidden_paths": forbidden,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    return AcceptanceContract(
        work_item_id=str(work_item_id),
        source_channel=str(source_channel or "telegram"),
        assertions=tuple(assertions),
        target_hints=tuple(file_hints + endpoints),
        forbidden_paths=tuple(forbidden),
        invariants=tuple(str(i).strip() for i in project_invariants if str(i).strip()),
        needs_clarification=False,
        clarification_question="",
        contract_hash=digest,
    )
