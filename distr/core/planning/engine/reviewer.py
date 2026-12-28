"""Phase 6: Opt-in Cross-Model Review & Steered Correction Loop.

After build, a reviewer model on a distinct tier/provider inspects worked
output against the compiled PlanTicketContract and files a steered correction
ticket when divergences are detected. Expensive; strictly opt-in and gated by
configured budget controls.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from sqlalchemy.orm import Session as OrmSession

from distr.core.db import engine as default_engine, get_session
from distr.core.db.kanban import KanbanBoard, KanbanTicket
from distr.core.db.planning_engine import (
    PlanReviewFinding,
    PlanTicketContract,
    ensure_planning_engine_tables,
)
from distr.core.db.workflow import PlanWorkspace

from .store import load_plan_spec

REVIEW_EST_COST_MICROUSD = 250_000  # $0.25 per cross-model review pass


def select_reviewer_route(builder_route: dict[str, Any]) -> dict[str, str]:
    """Choose a reviewer model on a distinct tier/provider from the builder."""
    b_provider = str(builder_route.get("model_provider") or "").lower()
    b_model = str(builder_route.get("model") or "").lower()
    b_tier = str(builder_route.get("assigned_tier") or builder_route.get("tier") or "medium").lower()

    if b_provider in {"local", "ollama"} or b_tier == "low":
        return {"reviewer_tier": "high", "reviewer_provider": "openai", "reviewer_model": "gpt-5.3-codex"}
    if "openai" in b_provider or "gpt" in b_model or "codex" in b_model:
        return {"reviewer_tier": "high", "reviewer_provider": "anthropic", "reviewer_model": "claude-sonnet-4-6"}
    return {"reviewer_tier": "high", "reviewer_provider": "openai", "reviewer_model": "gpt-5.3-codex"}


def _deterministic_contract_audit(
    contract: dict[str, Any],
    built_output: dict[str, Any],
) -> list[dict[str, str]]:
    """Verify worked output deterministically against the PlanTicketContract."""
    divergences: list[dict[str, str]] = []
    scope = contract.get("scope") or {}

    if built_output.get("test_passed") is False:
        divergences.append({
            "axis": "behaviour",
            "code": "tests_failed",
            "detail": "Validation tests reported failure for this contract.",
        })

    # Check declared file targets
    expected_files = list(contract.get("file_targets") or [])
    touched_files = set(built_output.get("files_touched") or [])
    if expected_files and touched_files:
        missing_files = [f for f in expected_files if f not in touched_files]
        if missing_files:
            divergences.append({
                "axis": "behaviour",
                "code": "missing_file_targets",
                "detail": f"Declared file targets not touched: {', '.join(missing_files)}.",
            })

    # Check declared elements & states in rendered HTML if provided
    rendered_html = str(built_output.get("rendered_html") or "")
    if rendered_html and contract.get("kind") == "page":
        lower_html = rendered_html.lower()
        for sec in scope.get("sections") or []:
            for el in sec.get("elements") or []:
                lbl = str(el.get("label") or "").strip()
                if lbl and lbl.lower() not in lower_html:
                    divergences.append({
                        "axis": "elements",
                        "code": "missing_element",
                        "detail": f"Declared element '{lbl}' ({el.get('kind')}) not found in rendered output.",
                    })
        tokens = scope.get("tokens") or {}
        accent = str(tokens.get("accent") or "").lower()
        if accent and accent not in lower_html and "--studio-accent" not in lower_html and "--pe-accent" not in lower_html:
            divergences.append({
                "axis": "design",
                "code": "token_mismatch",
                "detail": f"Expected accent token {accent} or semantic token variable not found in rendered output.",
            })

    return divergences


def run_cross_model_review(
    workspace_id: int,
    contract_key: str,
    built_output: dict[str, Any],
    *,
    opt_in: bool = False,
    file_correction_ticket: bool = True,
    reviewer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    session: OrmSession | None = None,
) -> dict[str, Any]:
    """Run opt-in cross-model review against a compiled contract and file a steered correction ticket on divergence."""
    t0 = time.perf_counter()
    spec, revision, _ = load_plan_spec(workspace_id, session=session)
    if spec is None:
        raise LookupError(f"No planning engine spec exists for workspace {workspace_id}.")

    enabled = bool(opt_in) or bool(spec.budget.get("review_opt_in", False))
    if not enabled:
        return {
            "workspace_id": int(workspace_id),
            "contract_key": contract_key,
            "skipped": True,
            "verdict": "skipped",
            "reason": "Cross-model review is opt-in. Pass opt_in=true or enable review_opt_in in plan budget.",
            "cost_microusd": 0,
        }

    max_cost_microusd = int(float(spec.budget.get("max_cost_usd", 5.0)) * 1_000_000)

    def _run(db: OrmSession) -> dict[str, Any]:
        row = (
            db.query(PlanTicketContract)
            .filter(
                PlanTicketContract.workspace_id == int(workspace_id),
                PlanTicketContract.contract_key == contract_key,
            )
            .first()
        )
        if row is None:
            raise LookupError(f"Contract {contract_key!r} not found in workspace {workspace_id}.")

        # Check cumulative review spend against budget cap
        prior_spend = sum(
            int(f.cost_microusd or 0)
            for f in db.query(PlanReviewFinding)
            .filter(PlanReviewFinding.workspace_id == int(workspace_id))
            .all()
        )
        if prior_spend + REVIEW_EST_COST_MICROUSD > max_cost_microusd:
            return {
                "workspace_id": int(workspace_id),
                "contract_key": contract_key,
                "skipped": True,
                "verdict": "blocked",
                "reason": (
                    f"Review blocked by budget cap (${(prior_spend + REVIEW_EST_COST_MICROUSD) / 1_000_000:.2f} "
                    f"> ${max_cost_microusd / 1_000_000:.2f})."
                ),
                "cost_microusd": 0,
            }

        routing = json.loads(row.routing_json or "{}")
        reviewer_route = select_reviewer_route(routing)
        contract_dict = {
            "contract_key": row.contract_key,
            "title": row.title,
            "kind": row.kind,
            "scope": json.loads(row.scope_json or "{}"),
            "constraints": json.loads(row.constraints_json or "[]"),
            "acceptance_criteria": json.loads(row.acceptance_criteria_json or "[]"),
            "validation_steps": json.loads(row.validation_steps_json or "[]"),
            "file_targets": json.loads(row.file_targets_json or "[]"),
            "depends_on": json.loads(row.depends_on_json or "[]"),
        }

        divergences = _deterministic_contract_audit(contract_dict, built_output)
        steering_notes = ""
        cost_microusd = REVIEW_EST_COST_MICROUSD

        if reviewer_fn is not None:
            packet = {
                "contract": contract_dict,
                "built_output": built_output,
                "builder_route": routing,
                "reviewer_route": reviewer_route,
                "deterministic_divergences": list(divergences),
            }
            ext = reviewer_fn(packet) or {}
            for d in ext.get("divergences") or []:
                if isinstance(d, dict):
                    divergences.append(d)
                else:
                    divergences.append({"axis": "behaviour", "code": "reviewer_finding", "detail": str(d)})
            steering_notes = str(ext.get("steering_notes") or "").strip()
            if "cost_microusd" in ext:
                cost_microusd = int(ext["cost_microusd"])

        verdict = "needs_correction" if divergences else "pass"
        if not steering_notes and divergences:
            steering_notes = "Resolve all listed contract divergences and re-run validation steps:\n" + "\n".join(
                f"- [{d.get('axis', 'contract')}] {d.get('detail', '')}" for d in divergences
            )

        correction_ticket_id: int | None = None
        if verdict == "needs_correction" and file_correction_ticket:
            ws = db.get(PlanWorkspace, int(workspace_id))
            if ws and ws.board_provider == "decisions" and ":" in str(ws.board_key or ""):
                try:
                    board_id = int(str(ws.board_key).split(":", 1)[1])
                    board = db.get(KanbanBoard, board_id)
                    lane = (
                        next((ln for ln in board.lanes if ln.name.lower() in {"backlog", "to do", "todo"}), None)
                        or (board.lanes[0] if board and board.lanes else None)
                    )
                    if board and lane:
                        ticket = KanbanTicket(
                            lane_id=lane.id,
                            title=f"[Correction] {row.title}",
                            description=(
                                f"<!-- plan_correction_ref: workspace={workspace_id} contract={contract_key} rev={revision} -->\n"
                                f"## Steered Correction for `{contract_key}`\n"
                                f"- **Reviewer**: `{reviewer_route['reviewer_provider']}/{reviewer_route['reviewer_model']}` ({reviewer_route['reviewer_tier']})\n"
                                f"- **Builder**: `{routing.get('model_provider', '')}/{routing.get('model', '')}`\n\n"
                                f"### Divergences\n"
                                + "\n".join(f"- **{d.get('code', 'divergence')}** ({d.get('axis', '')}): {d.get('detail', '')}" for d in divergences)
                                + f"\n\n### Steering Notes\n{steering_notes}\n"
                            ),
                            priority="high",
                            complexity=row.complexity or "medium",
                            position=len(lane.tickets),
                            linked_project_id=board.default_project_id or ws.project_id,
                            parent_ticket_id=row.kanban_ticket_id,
                            source_provider="plan_engine_review",
                            source_external_id=f"corr:{workspace_id}:{contract_key}:{int(time.time())}",
                            source_label=f"review:{ws.board_name}",
                        )
                        db.add(ticket)
                        db.flush()
                        correction_ticket_id = int(ticket.id)
                except Exception:
                    correction_ticket_id = None

        finding = PlanReviewFinding(
            workspace_id=int(workspace_id),
            contract_key=contract_key,
            builder_model=f"{routing.get('model_provider', '')}/{routing.get('model', '')}".strip("/"),
            reviewer_tier=reviewer_route["reviewer_tier"],
            reviewer_model=f"{reviewer_route['reviewer_provider']}/{reviewer_route['reviewer_model']}",
            verdict=verdict,
            divergences_json=json.dumps(divergences, ensure_ascii=False),
            steering_notes=steering_notes,
            correction_ticket_id=correction_ticket_id,
            cost_microusd=cost_microusd,
        )
        db.add(finding)
        row.review_status = "passed" if verdict == "pass" else "needs_correction"
        db.flush()

        return {
            "id": int(finding.id),
            "workspace_id": int(workspace_id),
            "contract_key": contract_key,
            "skipped": False,
            "verdict": verdict,
            "builder_model": finding.builder_model,
            "reviewer_tier": finding.reviewer_tier,
            "reviewer_model": finding.reviewer_model,
            "divergences": divergences,
            "steering_notes": steering_notes,
            "correction_ticket_id": correction_ticket_id,
            "cost_microusd": cost_microusd,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    if session is not None:
        return _run(session)
    ensure_planning_engine_tables(default_engine)
    with get_session() as db:
        result = _run(db)
        db.commit()
        return result
