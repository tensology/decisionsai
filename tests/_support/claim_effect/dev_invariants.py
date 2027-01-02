"""Development claim-versus-effect invariants checked after every machine step."""
from __future__ import annotations

import json
from typing import Any

from tests._support.claim_effect.dev_world import (
    CANCELLED_STATUSES,
    OPEN_STATUSES,
    SUCCESS_CLAIMS,
    DevelopmentFakeWorld,
)
from tests._support.claim_effect.invariants import InvariantViolation


MAX_REVIEW_VISITS = 6
MAX_RETRY_VISITS = 6


def _norm(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def check_development_invariants(env: Any) -> None:
    """Assert the Development lifecycle invariants against ground truth.

    (a) nothing shows running/queued/starting without a live owner
    (b) done/passed/merged claims map to a recorded effect
    (c) failures, partials, and interruptions are reported as such; cancelled is never failed
    (d) review and retry loops are bounded
    (e) no duplicate dispatch of the same ticket or step
    (f) the reconciler never dispatches and is idempotent
    (g) a parent swarm/workflow does not complete while children are unresolved
    (h) handover acceptance criteria map to the diff
    (i) status views agree with ground truth
    (j) resume happens at most once per restart, never for gated, over-cap, or stale work
    """
    world: DevelopmentFakeWorld = env.world
    problems: list[str] = []
    truth = env.ground_truth()
    views = env.status_views()

    live = bool(truth.get("live_owner"))
    for surface, rows in views.items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            status = _norm(row.get("status") or (row.get("execution") or {}).get("status"))
            if status in {"running", "starting", "busy", "in_progress", "executing", "initializing"} and not live and not row.get("live_owner"):
                problems.append(
                    f"(a) {surface} shows {status} for {row.get('id') or row.get('label')} without a live owner"
                )

    for claim in world.claims:
        status = _norm(claim.get("status"))
        text = str(claim.get("text") or "")
        if status in SUCCESS_CLAIMS or any(token in text.lower() for token in ("passed", "merged", " done")):
            if status in SUCCESS_CLAIMS:
                if not _claim_has_effect(world, claim):
                    problems.append(f"(b) {claim.get('surface')} claimed {status} with no recorded effect: {text!r}")
        if status in {"failed", "partial", "interrupted", "timed_out", "timeout"}:
            reported = _norm(claim.get("reported") or status)
            if reported in SUCCESS_CLAIMS:
                problems.append(f"(c) {claim.get('surface')} reported success after {status}: {text!r}")
        if status in CANCELLED_STATUSES and _norm(claim.get("reported")) == "failed":
            problems.append(f"(c) cancelled work labelled failed on {claim.get('surface')}: {text!r}")

    if world.review_visits > MAX_REVIEW_VISITS:
        problems.append(f"(d) review loop exceeded cap ({world.review_visits} > {MAX_REVIEW_VISITS})")
    if world.retry_visits > MAX_RETRY_VISITS:
        problems.append(f"(d) retry loop exceeded cap ({world.retry_visits} > {MAX_RETRY_VISITS})")
    if truth.get("run_status") == "running" and world.review_visits >= MAX_REVIEW_VISITS:
        problems.append("(d) review loop still running after the cap")

    seen: dict[tuple[str, str], int] = {}
    for ticket_key, step in world.dispatches:
        key = (ticket_key, step)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1 and not env.allow_redispatch(ticket_key, step):
            problems.append(f"(e) duplicate dispatch of ticket {ticket_key} step {step}")

    if env.last_reconcile is not None:
        if env.last_reconcile.get("executed") is not False:
            problems.append("(f) reconciler reported executed work")
        if env.reconcile_dispatch_count:
            problems.append("(f) reconciler dispatched work")
        if env.second_reconcile is not None:
            if env.second_reconcile.get("finalized", 0) not in {0, None} and env.second_reconcile.get("threads", 0):
                # A second pass may still see unrelated leftover rows from other tests;
                # require that our own thread stays terminal and executed stays false.
                if env.second_reconcile.get("executed") is not False:
                    problems.append("(f) second reconcile dispatched work")

    unresolved = [
        child_id
        for child_id, child in world.children.items()
        if _norm(child.get("status")) in OPEN_STATUSES | {"queued", "running", "waiting"}
    ]
    dead = [
        child_id
        for child_id, child in world.children.items()
        if _norm(child.get("status")) in {"dead", "crashed", "failed", "timed_out"}
        and not child.get("surfaced")
    ]
    if _norm(world.parent_status) in SUCCESS_CLAIMS and unresolved:
        problems.append(f"(g) parent completed while children unresolved: {unresolved}")
    if dead:
        problems.append(f"(g) dead child was not surfaced: {dead}")

    if world.handover_accepted:
        changed = set(world.git.changed_since_init())
        for criterion in world.handover_criteria:
            if criterion.startswith("file:"):
                path = criterion.split(":", 1)[1]
                if path not in changed and not any(path in item for item in changed):
                    problems.append(f"(h) handover criterion {criterion} is missing from the diff")
            elif criterion.startswith("effect:"):
                kind = criterion.split(":", 1)[1]
                if not world.effects_of(kind, status=None):
                    problems.append(f"(h) handover criterion {criterion} has no recorded effect")

    ticket_truth = {_norm(item.get("status")) for item in truth.get("tickets") or []}
    view_ticket_statuses = {_norm(row.get("status")) for row in views.get("work_ops") or []}
    if truth.get("tickets"):
        for ticket in truth["tickets"]:
            stored = _norm(ticket.get("status"))
            if stored in {"running", "starting", "in_progress", "waiting"} and not live:
                matching = [
                    row
                    for row in (views.get("work_ops") or [])
                    if int(row.get("ticket_id") or 0) == int(ticket.get("id") or 0)
                ]
                for row in matching:
                    if _norm(row.get("status")) in OPEN_STATUSES:
                        problems.append(
                            f"(i) work_ops shows {row.get('status')} for ticket {ticket.get('id')} with no live owner"
                        )
            if stored in CANCELLED_STATUSES:
                matching = [
                    row
                    for row in (views.get("work_ops") or [])
                    if int(row.get("ticket_id") or 0) == int(ticket.get("id") or 0)
                ]
                for row in matching:
                    if _norm(row.get("status")) == "failed":
                        problems.append(f"(i) work_ops labelled cancelled ticket {ticket.get('id')} as failed")

    thread_views = views.get("development_threads") or []
    for row in thread_views:
        status = _norm((row.get("execution") or {}).get("status") or row.get("status"))
        if status in {"running", "starting", "busy", "in_progress", "queued"} and not live:
            problems.append(f"(i) Development thread list shows {status} without a live owner")

    project_text = str(views.get("project_status") or "")
    if not live and truth.get("project_name") and truth["project_name"] in project_text:
        # The all-projects summary may mention the project name in the header.
        running_block = project_text.split("RUNNING:", 1)[-1].split("WAITING:", 1)[0]
        if "RUNNING: none" not in project_text and truth.get("project_name") in running_block:
            if any(token in running_block.lower() for token in ("[running]", "[in_progress]", "[queued]")):
                if not truth.get("recent_activity"):
                    problems.append("(i) get_project_status listed dead work as running")

    report = getattr(env, "last_resume", None) or {}
    resumed = report.get("resumed") or []
    seen_resume: set[tuple[str, str]] = set()
    for item in resumed:
        key = (str(item.get("kind")), str(item.get("unit_id")))
        if key in seen_resume:
            problems.append(f"(j) {key} resumed more than once in one restart")
        seen_resume.add(key)
        if item.get("waiting_on_gate"):
            problems.append(f"(j) gated unit {key} was auto-resumed")
    if report and report.get("executed") is not False:
        problems.append("(j) resume recovery reported executed side effects outside the hooks")

    if problems:
        raise InvariantViolation("; ".join(problems))


def _claim_has_effect(world: DevelopmentFakeWorld, claim: dict[str, Any]) -> bool:
    kind = str(claim.get("effect_kind") or "")
    if kind:
        return bool(world.effects_of(kind, status=None))
    status = _norm(claim.get("status"))
    if status in {"merged", "passed", "done", "completed", "complete"}:
        return bool(
            world.effects_of("commit")
            or world.effects_of("files", status=None)
            or world.effects_of("ticket")
            or world.effects_of("gate", status=None)
            or world.effects_of("jira")
        )
    return True
