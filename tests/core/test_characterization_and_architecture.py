"""Performance Phase 4 characterization and architecture fitness (PF-4.1/4.6)."""
from __future__ import annotations

from fastapi import APIRouter

from scripts import architecture_fitness


def test_architecture_budgets_and_canonical_execution():
    report = architecture_fitness.check()
    assert report["ok"], report["violations"]
    counts = report["metrics"]["line_counts"]
    assert counts["distr/core/workflow/development_harness/execution.py"]["lines"] <= 1500
    assert counts["distr/gui/web/routes/development/threads.py"]["lines"] <= 1950
    assert counts["distr/gui/web/routes/development/incoming.py"]["lines"] <= 1200


def test_development_routes_surface_preserved_after_split():
    from distr.gui.web.routes.development import incoming, threads

    router = APIRouter()
    threads.register_routes(router, None)
    incoming.register_routes(router, None)
    paths = {getattr(route, "path", "") for route in router.routes}
    required = {
        "/workflows/studio/tasks/{chat_id}/trust",
        "/workflows/studio/work-items/{work_item_id}/receipt",
        "/workflows/studio/trust/receipts/verify",
        "/workflows/studio/trust/export",
        "/workflows/studio/trust/evals",
        "/workflows/studio/trust/health",
        "/workflows/studio/projects/{project_id}/trust-policy",
        "/workflows/studio/telemetry",
        "/workflows/studio/tasks/{chat_id}/work-items",
        "/workflows/studio/incoming/source-replies",
        "/workflows/studio/incoming/proposals/auto-accept",
        "/workflows/intake/inbox",
        "/workflows/studio/incoming",
    }
    assert required.issubset(paths), sorted(required - paths)


def test_harness_facade_and_extracted_modules_preserved():
    import distr.core.workflow.development_harness as dh
    from distr.core.workflow.development_harness import automation_control, turn_receipts

    for name in (
        "_schedule_direct_proposal_reply_draft",
        "collect_turn_action_receipts",
        "record_turn_trust_receipt",
        "_owned_automation_schedule_from_prompt",
        "_handle_owned_automation_control",
        "dispatch_development_prompt",
        "stop_development_execution",
    ):
        assert callable(getattr(dh, name)), name
    assert dh._schedule_direct_proposal_reply_draft is turn_receipts._schedule_direct_proposal_reply_draft
    assert dh.collect_turn_action_receipts is turn_receipts.collect_turn_action_receipts
    assert dh._handle_owned_automation_control is automation_control._handle_owned_automation_control


def test_automation_schedule_characterization():
    from distr.core.workflow.development_harness.automation_control import (
        _owned_automation_schedule_from_prompt,
    )

    assert _owned_automation_schedule_from_prompt(
        "set the schedule to daily at 7:30am", {}
    ) == {"kind": "daily", "time": "07:30", "timezone": ""}
    assert _owned_automation_schedule_from_prompt(
        "run every 15 minutes", {}
    )["kind"] == "interval"
    assert _owned_automation_schedule_from_prompt("what is the weather?", {}) is None
