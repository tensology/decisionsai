"""Canonical execution boundary: one place that compiles contracts and runs the gates.

Entry points (direct turns, workflows, proposals, queued WorkItems, chunks,
remote/voice input) delegate authorization here so policy, telemetry and
readiness behaviour cannot drift between callers.
"""
from __future__ import annotations

from typing import Any

from distr.core.perf import span as perf_span


def authorize_direct_turn(
    *,
    chat_id: int,
    prompt: str,
    project_id: int | None = None,
    ticket_id: int | None = None,
    metadata: dict[str, Any] | None = None,
    read_only: bool = False,
    autonomy_level: str = "full",
    source: str = "development_turn",
    entry_point: str = "canonical_execution.direct_turn",
) -> dict[str, Any]:
    from distr.core.trust.contract import compile_turn_contract
    from distr.core.trust.gate import require_execution_gate

    with perf_span("execution.authorize_direct_turn", chat_id=chat_id, source=source):
        contract = compile_turn_contract(
            chat_id=int(chat_id), prompt=prompt, project_id=project_id,
            ticket_id=ticket_id, metadata=metadata, read_only=read_only,
            autonomy_level=autonomy_level, source=source,
        )
        gate = require_execution_gate(contract, action="start_turn", entry_point=entry_point)
    return {"contract": contract, "gate": gate, "token": gate.get("token")}


def authorize_work_item(
    work_item: dict[str, Any],
    *,
    action: str = "start_work_item",
    entry_point: str = "canonical_execution.work_item",
    **kwargs: Any,
) -> dict[str, Any]:
    from distr.core.trust.gate import require_work_item_gate

    with perf_span("execution.authorize_work_item", action=action, work_item_id=(work_item or {}).get("id")):
        gate = require_work_item_gate(work_item, action=action, entry_point=entry_point, **kwargs)
    contract = work_item.get("trust_contract") if isinstance(work_item, dict) else None
    return {"contract": contract, "gate": gate, "token": gate.get("token")}


def authorize_workflow(
    *,
    workflow_id: int,
    context: str = "",
    workflow_name: str = "",
    project_id: int | None = None,
    thread_id: int | None = None,
    ticket_id: int | None = None,
    source: str = "workflow",
    source_ref: str = "",
    metadata: dict[str, Any] | None = None,
    risk: str = "low",
    entry_point: str = "canonical_execution.workflow",
) -> dict[str, Any]:
    from distr.core.trust.contract import compile_workflow_contract
    from distr.core.trust.gate import require_execution_gate

    with perf_span("execution.authorize_workflow", workflow_id=workflow_id, project_id=project_id):
        contract = compile_workflow_contract(
            workflow_id=int(workflow_id), context=context, workflow_name=workflow_name,
            project_id=project_id, thread_id=thread_id, ticket_id=ticket_id,
            source=source, source_ref=source_ref, metadata=metadata, risk=risk,
        )
        gate = require_execution_gate(contract, action="start_workflow", entry_point=entry_point)
    return {"contract": contract, "gate": gate, "token": gate.get("token")}


def authorize_proposal(
    proposal: dict[str, Any],
    *,
    thread_id: int | None = None,
    project_id: int | None = None,
    entry_point: str = "canonical_execution.proposal",
) -> dict[str, Any]:
    from distr.core.trust.contract import compile_proposal_contract
    from distr.core.trust.gate import require_execution_gate

    with perf_span("execution.authorize_proposal", project_id=project_id):
        contract = compile_proposal_contract(proposal, thread_id=thread_id, project_id=project_id)
        gate = require_execution_gate(contract, action="start_work_item", entry_point=entry_point)
    return {"contract": contract, "gate": gate, "token": gate.get("token")}
