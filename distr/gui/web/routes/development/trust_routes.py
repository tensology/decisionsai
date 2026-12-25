"""Trust Kernel HTTP routes (scorecard, receipts, export, policy packs, evals)."""
from __future__ import annotations

import asyncio
import logging

from fastapi import Query, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


def register_trust_routes(router, templates=None):
    @router.get("/workflows/studio/tasks/{chat_id}/trust")
    async def workflow_studio_task_trust(chat_id: int, work_item_id: str | None = Query(default=None)):
        """Trust Scorecard for a Development thread's current WorkItem."""
        try:
            from distr.core.workflow.thread_state import get_task_trust
            from distr.core.perf import span as perf_span

            with perf_span("api.threads.task_trust", chat_id=int(chat_id)):
                payload = await asyncio.to_thread(get_task_trust, int(chat_id), work_item_id=work_item_id)
            return JSONResponse({"success": True, **payload}, headers={"Cache-Control": "no-store"})
        except Exception as e:
            logger.error("Thread trust scorecard failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/work-items/{work_item_id}/receipt")
    async def workflow_studio_work_item_receipt(work_item_id: str):
        try:
            from distr.core.workflow.thread_state import get_work_item_receipt

            payload = await asyncio.to_thread(get_work_item_receipt, str(work_item_id))
            return JSONResponse({"success": True, **payload}, headers={"Cache-Control": "no-store"})
        except Exception as e:
            logger.error("WorkItem receipt failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/trust/receipts/verify")
    async def workflow_studio_trust_receipts_verify():
        try:
            from distr.core.trust.receipts import verify_receipt_chain

            chain = await asyncio.to_thread(verify_receipt_chain)
            return JSONResponse({"success": bool(chain.get("ok")), **chain}, headers={"Cache-Control": "no-store"})
        except Exception as e:
            logger.error("Trust receipt verify failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/trust/export")
    async def workflow_studio_trust_export(
        work_item_id: str | None = Query(default=None),
        since: str | None = Query(default=None),
    ):
        try:
            from distr.core.trust.audit import export_audit_bundle

            bundle = await asyncio.to_thread(export_audit_bundle, work_item_id=work_item_id, since=since)
            return JSONResponse({"success": True, **bundle}, headers={"Cache-Control": "no-store"})
        except Exception as e:
            logger.error("Trust audit export failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/projects/{project_id}/trust-policy")
    async def workflow_studio_get_project_trust_policy(project_id: int):
        try:
            from distr.core.trust.policy_packs import load_project_policy

            policy = await asyncio.to_thread(load_project_policy, int(project_id))
            return JSONResponse({"success": True, "project_id": int(project_id), "policy": policy})
        except Exception as e:
            logger.error("Project trust policy load failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.put("/workflows/studio/projects/{project_id}/trust-policy")
    async def workflow_studio_put_project_trust_policy(project_id: int, request: Request):
        try:
            from distr.core.trust.policy_packs import save_project_policy

            body = await request.json()
            if not isinstance(body, dict):
                return JSONResponse({"error": "A JSON policy object is required."}, status_code=422)
            policy = await asyncio.to_thread(save_project_policy, int(project_id), body)
            return JSONResponse({"success": True, "project_id": int(project_id), "policy": policy})
        except Exception as e:
            logger.error("Project trust policy save failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/trust/evals")
    async def workflow_studio_trust_evals(project_id: int | None = Query(default=None)):
        """Run the deterministic golden/fault continuous-eval suite."""
        try:
            from distr.core.trust.evals import run_continuous_evals

            report = await asyncio.to_thread(run_continuous_evals, project_id=project_id)
            return JSONResponse({"success": bool(report.get("ok")), **report})
        except Exception as e:
            logger.error("Trust evals failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/trust/health")
    async def workflow_studio_trust_health(limit: int = Query(default=500, ge=1, le=5000)):
        """Trust Kernel mode and recent shadow/deny telemetry by entry point."""
        try:
            from distr.core.trust.gate import execution_gate_health
            from distr.core.workflow.queue_metrics import load_events

            def collect():
                health = execution_gate_health()
                all_events = [
                    row for row in load_events(limit=int(limit) * 6)
                    if row.get("event") in {"trust_gate_evaluated", "trust_tool_evaluated"}
                ]
                gate_rows = [row for row in all_events if row.get("event") == "trust_gate_evaluated"][-int(limit):]
                tool_rows = [row for row in all_events if row.get("event") == "trust_tool_evaluated"][-int(limit):]
                by_entry: dict[str, dict[str, int]] = {}
                for row in gate_rows:
                    entry = str(row.get("entry_point") or "unknown")
                    bucket = by_entry.setdefault(entry, {"evaluated": 0, "would_deny": 0, "blocked": 0, "shadow_denied": 0})
                    bucket["evaluated"] += 1
                    if row.get("would_deny"):
                        bucket["would_deny"] += 1
                    if row.get("blocked"):
                        bucket["blocked"] += 1
                    if row.get("shadow_denied"):
                        bucket["shadow_denied"] += 1
                by_tool: dict[str, dict[str, int]] = {}
                for row in tool_rows:
                    key = f"{row.get('entry_point') or 'unknown'}:{row.get('action') or 'unknown'}"
                    bucket = by_tool.setdefault(key, {"evaluated": 0, "would_deny": 0, "blocked": 0})
                    bucket["evaluated"] += 1
                    if row.get("would_deny"):
                        bucket["would_deny"] += 1
                    if row.get("blocked"):
                        bucket["blocked"] += 1
                recent = sorted([*gate_rows, *tool_rows], key=lambda row: str(row.get("ts") or ""))[-50:]
                return {**health, "gate_events": by_entry, "tool_events": by_tool, "recent_events": recent}

            from distr.core.perf import span as perf_span

            with perf_span("api.threads.trust_health", limit=int(limit)):
                payload = await asyncio.to_thread(collect)
            return JSONResponse({"success": True, **payload})
        except Exception as e:
            logger.error("Trust health failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)
