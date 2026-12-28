"""Unified execution routing gateway for Development threads and Incoming proposals.

Provides one decision contract shared by:
- ``POST /workflows/studio/routing-assessment`` (preview)
- ``POST /workflows/studio/tasks`` (submission)
- ``create_proposal_thread`` (Incoming proposal handoff)

Ensures preview and dispatch agree, incorporates assessed complexity into
workflow vs direct decisions, and resolves complexity-aware model routes
without breaking explicit manual overrides.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from distr.core.workflow.execution_mode import (
    allocate_development_request,
    assess_development_request,
    choose_proposal_execution_mode,
    proposal_execution_scope,
)


def decide_execution(
    instruction: str = "",
    *,
    source: str = "web",
    assessment: dict[str, Any] | None = None,
    project_id: int | None = None,
    project_hint: str = "",
    project_folder: str = "",
    resolve_workflow: bool = False,
    proposal: dict[str, Any] | None = None,
    board: Any = None,
) -> dict[str, Any]:
    """Return a unified execution plan dict for Development or Incoming work."""
    if source == "incoming_proposal" and isinstance(proposal, dict):
        scope = proposal_execution_scope(proposal)
        scope_text = "\n".join(part for part in [scope["title"], scope["description"], *scope["tasks"]] if part).strip()
        computed = dict(assessment) if isinstance(assessment, dict) else assess_development_request(
            scope_text or instruction,
            ticket_title=scope["title"],
            ticket_description=scope["description"],
        )
        decision = choose_proposal_execution_mode(
            proposal,
            assessment=computed,
            project_id=project_id,
            project_hint=project_hint,
            project_folder=project_folder,
            resolve_workflow=resolve_workflow,
        )
        complexity = str(decision.get("complexity") or computed.get("complexity") or "medium").lower()
        complexity_route: dict[str, Any] | None = None
        try:
            from distr.core.kanban.ticket_policy import resolve_ticket_cli_route

            complexity_route = resolve_ticket_cli_route(None, complexity, board=board)
        except Exception:
            complexity_route = None
        return {
            **decision,
            "complexity": complexity,
            "signals": list(decision.get("signals") or computed.get("signals") or []),
            "complexity_route": complexity_route,
            "source": "incoming_proposal",
        }

    computed = dict(assessment) if isinstance(assessment, dict) else assess_development_request(instruction)
    decision = allocate_development_request(
        instruction,
        assessment=computed,
        project_id=project_id,
        project_hint=project_hint,
        project_folder=project_folder,
        resolve_workflow=resolve_workflow,
    )
    return {
        **decision,
        "complexity": str(decision.get("complexity") or computed.get("complexity") or "medium").lower(),
        "source": source,
    }


@dataclass(frozen=True)
class RelayRoute:
    """A trusted, pinned adapter for one model and task category.

    The adapter must enforce the quoted maximum, including input, output and
    fees, before sending anything. A provider without a hard bound is ineligible.
    Estimates include expected repeat and escalation costs from prior runs.
    """

    model: str
    destination: str
    kind: str
    task: str
    rate_version: str
    max_microusd: int
    max_output_tokens: int
    invoke: Callable
    expected_microusd: int
    repair_microusd: int = 0
    verification_microusd: int = 0
    escalation_microusd: int = 0
    max_input_bytes: int = 128_000
    observations: int = 0
    failures: int = 0

    @property
    def estimate(self):
        return (self.expected_microusd + self.repair_microusd
                + self.verification_microusd + self.escalation_microusd)

    def eligible(self, task, destinations):
        costs = (self.max_microusd, self.expected_microusd, self.repair_microusd,
                 self.verification_microusd, self.escalation_microusd)
        return (self.task == task and self.kind in {"tool", "local", "hosted"}
                and bool(self.model and self.rate_version and self.destination)
                and self.destination in destinations and callable(self.invoke)
                and all(type(n) is int and 0 <= n < 2**63 for n in costs)
                and self.expected_microusd <= self.max_microusd
                and all(type(n) is int and n > 0 for n in (self.max_input_bytes, self.max_output_tokens)))


def select_relay_route(routes, task, destinations, *, allowed_models):
    """Compare only pre-approved task-specific quotes. No implicit fallback."""
    eligible = [r for r in routes if r.model in allowed_models and r.eligible(task, destinations)]
    if not eligible:
        raise ValueError(f"No approved bounded route for {task}")
    return min(eligible, key=lambda r: (r.kind != "tool", r.estimate,
                                        r.failures / (r.observations + 1), r.kind != "local",
                                        r.model, r.destination))
