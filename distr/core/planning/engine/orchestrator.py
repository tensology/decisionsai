"""Phase 4: Wave-gated Swarm and Development Thread Orchestration.

Dispatches compiled PlanTicketContracts across parallel waves:
  - Independent contracts in the same wave execute in parallel with exclusive
    file leases (reusing FileLeaseTable + SwarmBlackboard).
  - Dependent contracts are strictly gated until all upstream ``depends_on``
    contracts complete; upstream failures block downstream dependents.
  - Sub-agents can call ``inspect_plan_context`` to inspect the Page Graph,
    upstream contracts, and resolved design tokens directly.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.orm import Session as OrmSession

from distr.core.db import Chat, engine as default_engine, get_session
from distr.core.db.planning_engine import (
    PlanSwarmRun,
    PlanTicketContract,
    ensure_planning_engine_tables,
)
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import DevelopmentWorkItem, PlanWorkspace
from distr.core.workflow.swarm_runtime import FileLeaseTable, SwarmBlackboard

from .compiler import persist_and_commit_contracts
from .graph import build_page_graph, drill_down_node
from .store import load_plan_spec


def inspect_plan_context(
    workspace_id: int,
    contract_key: str,
    *,
    session: OrmSession | None = None,
) -> dict[str, Any]:
    """Direct read API for sub-agents to inspect Page Graph & contract context."""
    spec, revision, _ = load_plan_spec(workspace_id, session=session)
    if spec is None:
        raise LookupError(f"No planning engine spec exists for workspace {workspace_id}.")

    graph = build_page_graph(spec)

    def _read(db: OrmSession) -> dict[str, Any]:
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

        deps = json.loads(row.depends_on_json or "[]")
        upstream_rows = (
            db.query(PlanTicketContract)
            .filter(
                PlanTicketContract.workspace_id == int(workspace_id),
                PlanTicketContract.contract_key.in_(deps),
            )
            .all()
            if deps
            else []
        )
        page_detail = (
            drill_down_node(spec, row.page_key)
            if row.page_key and any(p.key == row.page_key for p in spec.pages)
            else None
        )
        return {
            "workspace_id": int(workspace_id),
            "plan_revision": revision,
            "contract": {
                "contract_key": row.contract_key,
                "title": row.title,
                "kind": row.kind,
                "page_key": row.page_key,
                "wave_index": row.wave_index,
                "complexity": row.complexity,
                "status": row.status,
                "scope": json.loads(row.scope_json or "{}"),
                "constraints": json.loads(row.constraints_json or "[]"),
                "acceptance_criteria": json.loads(row.acceptance_criteria_json or "[]"),
                "validation_steps": json.loads(row.validation_steps_json or "[]"),
                "file_targets": json.loads(row.file_targets_json or "[]"),
                "depends_on": deps,
                "routing": json.loads(row.routing_json or "{}"),
            },
            "upstream_contracts": [
                {
                    "contract_key": u.contract_key,
                    "title": u.title,
                    "status": u.status,
                    "file_targets": json.loads(u.file_targets_json or "[]"),
                }
                for u in upstream_rows
            ],
            "page_detail": page_detail,
            "page_graph": {
                "nodes": graph["nodes"],
                "edges": graph["edges"],
                "waves": graph["waves"],
            },
            "project_tokens": dict(spec.tokens),
        }

    if session is not None:
        return _read(session)
    ensure_planning_engine_tables(default_engine)
    with get_session() as db:
        return _read(db)


def _ensure_development_thread(
    db: OrmSession,
    workspace: PlanWorkspace,
    contract_row: PlanTicketContract,
) -> int:
    """Map a compiled ticket contract to a durable Development thread (Chat + DevelopmentWorkItem)."""
    if contract_row.development_chat_id:
        existing = db.get(Chat, int(contract_row.development_chat_id))
        if existing is not None:
            return int(existing.id)

    identity_key = f"plan_engine:{workspace.id}:{contract_row.contract_key}"
    work_item = (
        db.query(DevelopmentWorkItem)
        .filter(DevelopmentWorkItem.identity_key == identity_key)
        .first()
    )
    if work_item is not None:
        contract_row.development_chat_id = int(work_item.chat_id)
        return int(work_item.chat_id)

    chat = Chat(
        title=f"[Plan] {contract_row.title}"[:120],
        project_id=workspace.project_id,
        params=json.dumps({
            "development": {
                "board_key": workspace.board_key,
                "board_provider": workspace.board_provider,
                "project_id": workspace.project_id,
                "plan_workspace_id": int(workspace.id),
                "plan_contract_key": contract_row.contract_key,
                "wave_index": int(contract_row.wave_index),
            }
        }),
    )
    db.add(chat)
    db.flush()

    work_item = DevelopmentWorkItem(
        chat_id=int(chat.id),
        identity_key=identity_key,
        source_type="plan_contract",
        board_provider=workspace.board_provider,
        board_key=workspace.board_key,
        ticket_key=contract_row.contract_key,
        local_ticket_id=contract_row.kanban_ticket_id,
        project_id=workspace.project_id,
        ticket_title=contract_row.title,
    )
    db.add(work_item)
    db.flush()
    contract_row.development_chat_id = int(chat.id)
    return int(chat.id)


def _default_dry_executor(contract: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    """Deterministic no-op executor used in dry_run mode."""
    return {
        "ok": True,
        "summary": f"Dry-run validated contract '{contract['contract_key']}' ({contract['complexity']} tier).",
        "files_touched": list(contract.get("file_targets") or []),
        "cost_microusd": 0,
    }


def dispatch_plan_swarm(
    workspace_id: int,
    *,
    dry_run: bool = True,
    max_workers: int = 4,
    create_threads: bool = True,
    executor: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    swarm_db_path: str | Path | None = None,
    session: OrmSession | None = None,
) -> dict[str, Any]:
    """Execute compiled plan contracts wave-by-wave with parallel fan-out and dependency gates."""
    t0 = time.perf_counter()
    compiled = persist_and_commit_contracts(workspace_id, commit_to_kanban=False, session=session)
    contracts = compiled["contracts"]
    routing_manifest = compiled["routing_manifest"]
    if not contracts:
        raise ValueError("No compiled contracts to dispatch.")

    spec, revision, _ = load_plan_spec(workspace_id, session=session)
    graph = build_page_graph(spec) if spec is not None else {"nodes": [], "edges": [], "waves": []}
    run_key = f"swarm-ws{workspace_id}-{uuid.uuid4().hex[:10]}"

    def _prepare_threads(db: OrmSession) -> dict[str, int]:
        ws = db.get(PlanWorkspace, int(workspace_id))
        if ws is None:
            raise LookupError(f"Plan workspace {workspace_id} not found.")
        rows = {
            r.contract_key: r
            for r in db.query(PlanTicketContract)
            .filter(PlanTicketContract.workspace_id == int(workspace_id))
            .all()
        }
        thread_map: dict[str, int] = {}
        if create_threads and not dry_run:
            for c in contracts:
                row = rows.get(c["contract_key"])
                if row is not None:
                    thread_map[c["contract_key"]] = _ensure_development_thread(db, ws, row)
        return thread_map

    if session is not None:
        thread_map = _prepare_threads(session)
    else:
        ensure_planning_engine_tables(default_engine)
        with get_session() as db:
            thread_map = _prepare_threads(db)
            db.commit()

    run_fn = executor or _default_dry_executor
    tmp_dir_ctx = None
    if swarm_db_path is None:
        tmp_dir_ctx = tempfile.TemporaryDirectory(prefix="plan-swarm-")
        bb_path = Path(tmp_dir_ctx.name) / "blackboard.db"
    else:
        bb_path = Path(swarm_db_path)

    status_by_key: dict[str, str] = {c["contract_key"]: "queued" for c in contracts}
    results_by_key: dict[str, dict[str, Any]] = {}
    wave_reports: list[dict[str, Any]] = []
    total_cost_microusd = 0
    chat_scope_id = int(workspace_id)

    try:
        leases = FileLeaseTable()
        with SwarmBlackboard(bb_path) as blackboard:
            blackboard.post(
                chat_scope_id,
                "coordinator",
                "contract",
                f"Swarm run {run_key} started for workspace {workspace_id} rev {revision} ({len(contracts)} contracts).",
                metadata={"run_key": run_key, "waves": len(compiled["waves"])},
            )

            by_key = {c["contract_key"]: c for c in contracts}
            for wave_entry in compiled["waves"]:
                wave_idx = int(wave_entry["wave"])
                wave_keys = list(wave_entry["contracts"])
                wave_t0 = time.perf_counter()

                # Dependency gate check before launching wave
                runnable: list[dict[str, Any]] = []
                blocked: list[dict[str, Any]] = []
                for ckey in wave_keys:
                    c = by_key[ckey]
                    unmet = [d for d in c.get("depends_on") or [] if status_by_key.get(d) != "completed"]
                    if unmet:
                        status_by_key[ckey] = "blocked"
                        results_by_key[ckey] = {
                            "contract_key": ckey,
                            "wave_index": wave_idx,
                            "status": "blocked",
                            "blocked_by": unmet,
                            "thread_id": thread_map.get(ckey),
                            "elapsed_ms": 0.0,
                        }
                        blocked.append(results_by_key[ckey])
                    else:
                        runnable.append(c)

                # Partition runnable contracts into lease-safe parallel batches
                remaining = list(runnable)
                wave_completed: list[dict[str, Any]] = []
                while remaining:
                    batch: list[dict[str, Any]] = []
                    deferred: list[dict[str, Any]] = []
                    leased_paths: set[str] = set()
                    for c in remaining:
                        targets = set(c.get("file_targets") or [])
                        if targets & leased_paths:
                            deferred.append(c)
                        else:
                            leased_paths.update(targets)
                            batch.append(c)

                    def _exec_one(contract: dict[str, Any]) -> dict[str, Any]:
                        ckey = contract["contract_key"]
                        owner = f"{run_key}:{ckey}"
                        targets = list(contract.get("file_targets") or [])
                        item_t0 = time.perf_counter()
                        lease_res = leases.acquire(chat_scope_id, owner, targets)
                        if not lease_res.get("ok"):
                            return {
                                "contract_key": ckey,
                                "wave_index": wave_idx,
                                "status": "failed",
                                "error": f"File lease conflict: {lease_res.get('conflicts')}",
                                "thread_id": thread_map.get(ckey),
                                "elapsed_ms": round((time.perf_counter() - item_t0) * 1000, 2),
                                "cost_microusd": 0,
                            }
                        try:
                            ctx = {
                                "workspace_id": int(workspace_id),
                                "run_key": run_key,
                                "plan_revision": revision,
                                "thread_id": thread_map.get(ckey),
                                "page_graph": graph,
                                "upstream_results": {
                                    d: results_by_key.get(d)
                                    for d in (contract.get("depends_on") or [])
                                },
                                "blackboard_messages": blackboard.read(chat_scope_id, limit=50),
                            }
                            out = run_fn(contract, ctx) or {}
                            ok = bool(out.get("ok", True))
                            res_status = "completed" if ok else "failed"
                            blackboard.post(
                                chat_scope_id,
                                ckey,
                                "status" if ok else "blocker",
                                str(out.get("summary") or out.get("error") or res_status),
                                metadata={"wave": wave_idx, "status": res_status},
                            )
                            return {
                                "contract_key": ckey,
                                "wave_index": wave_idx,
                                "status": res_status,
                                "summary": str(out.get("summary") or ""),
                                "error": str(out.get("error") or ""),
                                "files_touched": list(out.get("files_touched") or targets),
                                "cost_microusd": int(out.get("cost_microusd") or 0),
                                "thread_id": thread_map.get(ckey),
                                "elapsed_ms": round((time.perf_counter() - item_t0) * 1000, 2),
                            }
                        except Exception as exc:
                            blackboard.post(chat_scope_id, ckey, "blocker", str(exc), metadata={"wave": wave_idx})
                            return {
                                "contract_key": ckey,
                                "wave_index": wave_idx,
                                "status": "failed",
                                "error": str(exc),
                                "thread_id": thread_map.get(ckey),
                                "elapsed_ms": round((time.perf_counter() - item_t0) * 1000, 2),
                                "cost_microusd": 0,
                            }
                        finally:
                            leases.release(chat_scope_id, owner)

                    workers = max(1, min(int(max_workers), len(batch)))
                    if workers == 1:
                        batch_results = [_exec_one(batch[0])]
                    else:
                        batch_results = []
                        with ThreadPoolExecutor(max_workers=workers) as pool:
                            futs = [pool.submit(_exec_one, c) for c in batch]
                            for fut in as_completed(futs):
                                batch_results.append(fut.result())

                    for res in batch_results:
                        ckey = res["contract_key"]
                        status_by_key[ckey] = res["status"]
                        results_by_key[ckey] = res
                        total_cost_microusd += int(res.get("cost_microusd") or 0)
                        wave_completed.append(res)

                    remaining = deferred

                wave_reports.append({
                    "wave": wave_idx,
                    "contracts": wave_keys,
                    "completed": sum(1 for k in wave_keys if status_by_key[k] == "completed"),
                    "failed": sum(1 for k in wave_keys if status_by_key[k] == "failed"),
                    "blocked": sum(1 for k in wave_keys if status_by_key[k] == "blocked"),
                    "elapsed_ms": round((time.perf_counter() - wave_t0) * 1000, 2),
                    "items": wave_completed + blocked,
                })
    finally:
        if tmp_dir_ctx is not None:
            tmp_dir_ctx.cleanup()

    completed_count = sum(1 for s in status_by_key.values() if s == "completed")
    failed_count = sum(1 for s in status_by_key.values() if s == "failed")
    blocked_count = sum(1 for s in status_by_key.values() if s == "blocked")
    if completed_count == len(contracts):
        overall_status = "completed"
    elif completed_count > 0:
        overall_status = "partial"
    else:
        overall_status = "failed"

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    progress = {
        "total": len(contracts),
        "completed": completed_count,
        "failed": failed_count,
        "blocked": blocked_count,
        "percent": round((completed_count / max(1, len(contracts))) * 100),
        "by_contract": results_by_key,
    }
    telemetry = {
        "elapsed_ms": elapsed_ms,
        "actual_cost_microusd": total_cost_microusd,
        "estimated_cost_microusd": routing_manifest["total_estimated_cost_microusd"],
        "wave_count": len(wave_reports),
    }

    def _persist_run(db: OrmSession) -> None:
        run_row = PlanSwarmRun(
            workspace_id=int(workspace_id),
            run_key=run_key,
            plan_revision=revision,
            status=overall_status,
            dry_run=bool(dry_run),
            waves_json=json.dumps(wave_reports, ensure_ascii=False),
            progress_json=json.dumps(progress, ensure_ascii=False),
            budget_json=json.dumps(routing_manifest, ensure_ascii=False),
            telemetry_json=json.dumps(telemetry, ensure_ascii=False),
            completed_at=utc_now_naive(),
        )
        db.add(run_row)
        rows = {
            r.contract_key: r
            for r in db.query(PlanTicketContract)
            .filter(PlanTicketContract.workspace_id == int(workspace_id))
            .all()
        }
        for ckey, st in status_by_key.items():
            if ckey in rows:
                rows[ckey].status = st
                rows[ckey].telemetry_json = json.dumps(results_by_key.get(ckey) or {}, ensure_ascii=False)

    if session is not None:
        _persist_run(session)
        session.flush()
    else:
        with get_session() as db:
            _persist_run(db)
            db.commit()

    return {
        "run_key": run_key,
        "workspace_id": int(workspace_id),
        "plan_revision": revision,
        "status": overall_status,
        "dry_run": bool(dry_run),
        "waves": wave_reports,
        "progress": progress,
        "telemetry": telemetry,
    }


def list_swarm_runs(workspace_id: int, *, limit: int = 20, session: OrmSession | None = None) -> list[dict[str, Any]]:
    """Return recent swarm runs for a workspace."""
    def _read(db: OrmSession) -> list[dict[str, Any]]:
        rows = (
            db.query(PlanSwarmRun)
            .filter(PlanSwarmRun.workspace_id == int(workspace_id))
            .order_by(PlanSwarmRun.id.desc())
            .limit(max(1, min(100, int(limit))))
            .all()
        )
        return [
            {
                "run_key": r.run_key,
                "workspace_id": int(r.workspace_id),
                "plan_revision": int(r.plan_revision),
                "status": r.status,
                "dry_run": bool(r.dry_run),
                "waves": json.loads(r.waves_json or "[]"),
                "progress": json.loads(r.progress_json or "{}"),
                "telemetry": json.loads(r.telemetry_json or "{}"),
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            }
            for r in rows
        ]

    if session is not None:
        return _read(session)
    ensure_planning_engine_tables(default_engine)
    with get_session() as db:
        return _read(db)
