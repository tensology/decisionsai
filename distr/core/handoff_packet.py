"""Compact work-packet handoff schema between DecisionsAI and external coding agents (e.g. Antigravity)."""

from __future__ import annotations

from typing import Any

from distr.core.receipts import build_step_contract, format_receipt_footer

HANDOFF_SCHEMA_VERSION = "1.0"


def build_handoff_packet(
    *,
    goal: str,
    repo_path: str,
    acceptance_criteria: list[str] | None = None,
    step_contract: dict[str, Any] | None = None,
    branch: str = "main",
    source_surface: str = "decisions",
    target_agent: str = "antigravity",
    ticket_id: int | None = None,
    run_id: int | None = None,
    receipts: list[dict[str, Any]] | None = None,
    status: str = "ready",
    constraints: list[str] | None = None,
) -> dict[str, Any]:
    """Build a normalized, machine-readable work packet for DecisionsAI <-> Antigravity handoffs."""
    contract = build_step_contract(step_contract)
    receipt_list = list(receipts or [])
    return {
        "schema_version": HANDOFF_SCHEMA_VERSION,
        "goal": str(goal or "").strip(),
        "repo_path": str(repo_path or "").strip(),
        "branch": str(branch or "main").strip() or "main",
        "source_surface": str(source_surface or "decisions").strip(),
        "target_agent": str(target_agent or "antigravity").strip(),
        "ticket_id": int(ticket_id) if ticket_id is not None else None,
        "run_id": int(run_id) if run_id is not None else None,
        "status": str(status or "ready").strip().lower(),
        "step_contract": contract,
        "acceptance_criteria": [str(c).strip() for c in (acceptance_criteria or []) if str(c).strip()],
        "constraints": [str(c).strip() for c in (constraints or []) if str(c).strip()],
        "receipts": receipt_list,
        "receipt_footer": format_receipt_footer(receipt_list),
    }


def validate_handoff_packet(packet: dict[str, Any]) -> list[str]:
    """Return a list of validation errors; empty list means the handoff packet is valid."""
    if not isinstance(packet, dict):
        return ["handoff packet must be a dict"]
    errors: list[str] = []
    if not str(packet.get("goal") or "").strip():
        errors.append("missing required field: goal")
    if not str(packet.get("repo_path") or "").strip():
        errors.append("missing required field: repo_path")
    if not isinstance(packet.get("step_contract"), dict):
        errors.append("missing required field: step_contract")
    criteria = packet.get("acceptance_criteria")
    if not isinstance(criteria, list) or not any(str(c).strip() for c in criteria):
        errors.append("acceptance_criteria must contain at least one criterion")
    return errors


def render_handoff_markdown(packet: dict[str, Any]) -> str:
    """Render a handoff packet as compact markdown for `.decisions/` or ticket notes."""
    contract = packet.get("step_contract") if isinstance(packet.get("step_contract"), dict) else {}
    lines = [
        f"# Work Packet ({packet.get('source_surface', 'decisions')} -> {packet.get('target_agent', 'antigravity')})",
        "",
        f"- **Goal:** {packet.get('goal', '')}",
        f"- **Repo:** `{packet.get('repo_path', '')}` (branch: `{packet.get('branch', 'main')}`)",
        f"- **Status:** `{packet.get('status', 'ready')}`",
    ]
    if packet.get("ticket_id") is not None:
        lines.append(f"- **Ticket ID:** `{packet['ticket_id']}`")
    if packet.get("run_id") is not None:
        lines.append(f"- **Run ID:** `{packet['run_id']}`")
    lines.append(
        "- **Step contract:** "
        f"file_change={bool(contract.get('requires_file_change'))}, "
        f"commit={bool(contract.get('requires_commit'))}, "
        f"push={bool(contract.get('requires_push'))}, "
        f"max_retries={int(contract.get('max_retries', 1))}"
    )
    criteria = packet.get("acceptance_criteria") or []
    if criteria:
        lines.append("")
        lines.append("## Acceptance Criteria")
        for item in criteria:
            lines.append(f"- [ ] {item}")
    constraints = packet.get("constraints") or []
    if constraints:
        lines.append("")
        lines.append("## Constraints")
        for item in constraints:
            lines.append(f"- {item}")
    footer = str(packet.get("receipt_footer") or "").strip()
    if footer:
        lines.append("")
        lines.append(f"## Receipts\n{footer}")
    return "\n".join(lines) + "\n"
