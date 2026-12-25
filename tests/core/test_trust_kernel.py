"""Trust Kernel v0: contract, policy, capabilities, Execution Gate, and first wiring."""

from __future__ import annotations

import pytest

from distr.core.trust.capabilities import CapabilityDenied, require_capability
from distr.core.trust.contract import (
    compile_trust_contract,
    compile_turn_contract,
    normalize_path,
    path_allowed,
    validate_trust_contract,
)
from distr.core.trust.gate import (
    PolicyDenied,
    authorize_execution,
    normalize_trust_kernel_mode,
    require_execution_gate,
    require_work_item_gate,
    trust_kernel_mode,
)
from distr.core.trust.policy import evaluate_policy


def _contract(**overrides):
    base = {
        "schema": 1,
        "id": "tc-fixture",
        "work_item_id": "wi-fixture",
        "project_id": 7,
        "goal": "Fix the report totals.",
        "risk": "low",
        "read_only": False,
        "allowed_read_paths": ["."],
        "allowed_write_paths": ["src/report"],
        "allowed_commands": ["*"],
        "forbidden_actions": [],
        "network_policy": "deny",
        "allowed_hosts": [],
        "secret_refs": [],
        "acceptance": ["report totals match"],
        "autonomy_level": "full",
    }
    base.update(overrides)
    return base


def test_work_item_compile_embeds_valid_trust_contract():
    from distr.core.workflow.work_item import compile_work_item

    item = compile_work_item(
        goal="Fix report totals.\n- [ ] totals match\n- [ ] tests pass",
        tasks=[{"title": "Edit report query", "allowed_paths": ["src/report.py"]}],
        project_id=7,
        thread_id=12,
    )
    contract = item["trust_contract"]
    assert validate_trust_contract(contract) == []
    assert contract["work_item_id"] == item["id"]
    assert contract["project_id"] == 7 and contract["thread_id"] == 12
    assert contract["read_only"] is False
    assert contract["allowed_write_paths"] == ["src/report.py"]
    assert "totals match" in contract["evidence_requirements"]


def test_read_only_work_item_contract_has_no_write_capability():
    from distr.core.workflow.work_item import compile_work_item

    item = compile_work_item(goal="Audit-only review of the payfast checkout", project_id=7, read_only=True)
    contract = item["trust_contract"]
    assert contract["read_only"] is True
    assert contract["allowed_write_paths"] == []
    assert {"write", "delete", "deploy", "production_mutation"} <= set(contract["forbidden_actions"])
    assert validate_trust_contract(contract) == []


def test_path_normalization_rejects_traversal_and_absolute_paths():
    assert normalize_path("./src/app.py") == "src/app.py"
    assert normalize_path("src/./app.py") == "src/app.py"
    with pytest.raises(ValueError):
        normalize_path("src/../../etc/passwd")
    with pytest.raises(ValueError):
        normalize_path("/etc/passwd")
    assert path_allowed(["src"], "src/app.py")
    assert not path_allowed(["src"], "srcx/app.py")
    assert path_allowed(["."], "anything/here.txt")


def test_policy_enforces_read_only_and_path_scopes():
    contract = _contract()
    assert evaluate_policy(contract, action="write", requested_path="src/report/query.py")["allowed"] is True
    denied = evaluate_policy(contract, action="write", requested_path="src/auth/login.py")
    assert denied["allowed"] is False and "outside" in " ".join(denied["reasons"])

    read_only = _contract(read_only=True, allowed_write_paths=[], forbidden_actions=["write", "delete"])
    assert evaluate_policy(read_only, action="write", requested_path="src/report/query.py")["action"] == "deny"
    assert evaluate_policy(read_only, action="command", command="rm -rf src/report")["action"] == "deny"
    assert evaluate_policy(read_only, action="command", command="echo hi > src/report/out.txt")["action"] == "deny"
    assert evaluate_policy(read_only, action="command", command="pytest -q tests/report.py")["allowed"] is True
    assert evaluate_policy(read_only, action="deploy")["action"] == "deny"
    assert evaluate_policy(read_only, action="network", network_host="example.com")["action"] == "deny"


def test_policy_requires_approval_for_secret_deploy_and_external_send():
    contract = _contract(risk="high", secret_refs=["DEPLOY_KEY"], allowed_write_paths=["."])
    assert evaluate_policy(contract, action="secret", secret_ref="OTHER")["action"] == "deny"
    secret = evaluate_policy(contract, action="secret", secret_ref="DEPLOY_KEY")
    assert secret["action"] == "require_approval" and secret["allowed"] is False
    assert evaluate_policy(contract, action="secret", secret_ref="DEPLOY_KEY", approved=True)["action"] == "allow"
    deploy = evaluate_policy(contract, action="deploy")
    assert deploy["action"] == "require_approval" and deploy["allowed"] is False
    assert evaluate_policy(contract, action="deploy", approved=True)["action"] == "allow"
    assert evaluate_policy(contract, action="external_send")["action"] == "require_approval"
    assert evaluate_policy(contract, action="external_send", approved=True)["action"] == "allow"


def test_invalid_or_missing_contract_is_denied():
    assert evaluate_policy(None, action="start")["action"] == "deny"
    assert evaluate_policy({}, action="start")["action"] == "deny"
    bad = _contract(allowed_write_paths=["../escape"])
    errors = validate_trust_contract(bad)
    assert any("traversal" in error or "not allowed" in error for error in errors)
    assert evaluate_policy(bad, action="start")["action"] == "deny"


def test_capability_token_blocks_read_only_write_and_outside_paths():
    read_only = _contract(read_only=True, allowed_write_paths=[], forbidden_actions=["write", "delete"])
    gate = authorize_execution(read_only, action="start_turn", mode="enforce")
    token = gate["token"]
    assert token is not None
    assert require_capability(token, "read", path="src/report/query.py") is True
    with pytest.raises(CapabilityDenied, match="read-only"):
        require_capability(token, "write", path="src/report/query.py")

    writable = _contract()
    token = authorize_execution(writable, action="start_turn", mode="enforce")["token"]
    assert require_capability(token, "write", path="src/report/query.py") is True
    with pytest.raises(CapabilityDenied):
        require_capability(token, "write", path="src/auth/login.py")


def test_gate_off_shadow_enforce_behavior_and_telemetry(monkeypatch, tmp_path):
    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    assert normalize_trust_kernel_mode("true") == "enforce"
    assert normalize_trust_kernel_mode("shadow") == "shadow"
    assert normalize_trust_kernel_mode("off") == "off"

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "off")
    assert trust_kernel_mode() == "off"
    assert require_execution_gate(None, action="start_turn", entry_point="test.off")["allowed"] is True

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "shadow")
    shadow = authorize_execution(None, action="start_turn", entry_point="test.shadow")
    assert shadow["mode"] == "shadow"
    assert shadow["allowed"] is True and shadow["would_deny"] is True and shadow["shadow_denied"] is True

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    with pytest.raises(PolicyDenied, match="trust contract"):
        require_execution_gate(None, action="start_turn", entry_point="test.enforce")
    valid = require_execution_gate(_contract(), action="start_turn", entry_point="test.enforce")
    assert valid["allowed"] is True and valid["token"] is not None

    from distr.core.workflow.queue_metrics import load_events

    events = [row for row in load_events() if row.get("event") == "trust_gate_evaluated"]
    assert any(row["entry_point"] == "test.shadow" and row["would_deny"] is True for row in events)
    assert any(row["entry_point"] == "test.enforce" and row["blocked"] is True for row in events)


def test_chunk_scheduler_gate_blocks_uncontracted_and_read_only_writes(monkeypatch):
    from distr.core.workflow.chunk_scheduler import claim_next_chunk, record_chunk_result
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")

    uncontracted = {
        "id": "wi-no-contract",
        "goal": "Fix a thing",
        "state": "queued",
        "chunks": [{"id": "chunk-1", "title": "Fix", "status": "pending", "evidence_required": []}],
    }
    assert claim_next_chunk(uncontracted) is None
    assert uncontracted["state"] == "blocked"
    assert "trust contract" in uncontracted["blocked_reason"].lower()
    with pytest.raises(PolicyDenied):
        require_work_item_gate(uncontracted, action="start_work_item", entry_point="test")

    read_only = compile_work_item(goal="Audit checkout permissions", project_id=7, read_only=True)
    chunk = claim_next_chunk(read_only)
    assert chunk is not None and chunk["status"] == "running"
    record_chunk_result(read_only, chunk["id"], passed=True, changed_paths=["src/checkout.py"])
    assert chunk["status"] == "failed"
    assert read_only["state"] == "blocked"
    assert "read-only" in (chunk["result"]["error"] or "").lower()
    assert chunk["trust_gate_error"]

    writable = compile_work_item(
        goal="Fix report totals",
        tasks=[{"title": "Edit report", "allowed_paths": ["src/report.py"]}],
        project_id=7,
    )
    chunk = claim_next_chunk(writable)
    assert chunk is not None
    record_chunk_result(writable, chunk["id"], passed=True, changed_paths=["src/report.py"])
    assert chunk["status"] == "passed"


def test_queued_followup_gate_blocks_uncontracted_work_item(monkeypatch):
    from distr.core.workflow.development_control import enqueue_command, list_commands_for_id
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.queued_submissions import start_next_followup
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    tid = int(ensure_development_thread(title="Trust gate queued", project_id=None, source_type="orchestrator"))
    item = compile_work_item(goal="Fix the settings footer alignment.", thread_id=tid)
    item.pop("trust_contract", None)
    command = enqueue_command(
        tid, "Fix the settings footer alignment.", source="orchestrator", command_type="followup",
        metadata={"work_item": item},
    )
    monkeypatch.setattr(
        "distr.core.workflow.queued_submissions.submission_metadata",
        lambda chat_id, metadata: dict(metadata or {}),
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_harness._require_saved_followup_scope",
        lambda *a, **k: None,
    )

    result = start_next_followup(tid, int(command["id"]), command["modified_at"])

    assert result["started"] is False and result["status"] == "blocked"
    assert "trust contract" in result["error"].lower()
    assert list_commands_for_id(int(command["id"]))["status"] == "failed"


def test_turn_contract_is_read_only_for_audit_and_plan_turns():
    contract = compile_turn_contract(
        chat_id=12, prompt="Audit the payfast integration without changing files",
        project_id=7, read_only=True, autonomy_level="plan",
    )
    assert contract["read_only"] is True and contract["allowed_write_paths"] == []
    assert validate_trust_contract(contract) == []
    writable = compile_turn_contract(chat_id=12, prompt="Fix the footer alignment.", project_id=7)
    assert writable["read_only"] is False and writable["allowed_write_paths"] == ["."]


def test_low_level_direct_turn_launch_blocks_without_contract_in_enforce(monkeypatch):
    import asyncio

    from distr.core.workflow.development_harness.execution import _run_execution

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")

    async def launch():
        await _run_execution(
            chat_id=1, turn_id=None, job_id="job-no-contract", project=None, metadata={},
            ticket_id=None, board_id=None, prompt="Fix a thing", assessment={},
            selected_route=("pi", "auto", {}, "light"), attachments=[], skill_ids=[],
            skill_recommendation="", use_playwright=False, autonomy_level="full",
            tool_event_id=None,
        )

    with pytest.raises(PolicyDenied, match="TrustContract"):
        asyncio.run(launch())


def test_dev_tools_settings_exposes_trust_kernel_mode():
    from distr.gui.web.routes.dev_tools_settings import _view

    assert _view({})["trust_kernel_mode"] == "off"
    assert _view({})["trust_verifier_enabled"] is True
    assert _view({"trust_kernel_mode": "shadow"})["trust_kernel_mode"] == "shadow"
    assert _view({"trust_kernel_mode": "invalid"})["trust_kernel_mode"] == "off"


def test_workflow_and_proposal_contracts_compile_with_scope_and_read_only():
    from distr.core.trust.contract import compile_proposal_contract, compile_workflow_contract

    workflow = compile_workflow_contract(
        workflow_id=5, context="Fix the report totals", workflow_name="Development",
        project_id=7, ticket_id=22, thread_id=12,
        metadata={"requested_execution_policy": {"read_only": True}, "allowed_paths": ["src/report.py"]},
    )
    assert validate_trust_contract(workflow) == []
    assert workflow["read_only"] is True and workflow["allowed_write_paths"] == []
    assert workflow["project_id"] == 7 and workflow["ticket_id"] == 22 and workflow["thread_id"] == 12

    writable = compile_workflow_contract(
        workflow_id=6, context="Fix checkout", project_id=2,
        metadata={"allowed_paths": ["src/checkout.py"]},
    )
    assert writable["read_only"] is False and writable["allowed_write_paths"] == ["src/checkout.py"]

    supplied = _contract(id="tc-supplied")
    kept = compile_workflow_contract(workflow_id=5, context="ignored", metadata={"trust_contract": supplied})
    assert kept["id"] == "tc-supplied"

    proposal = compile_proposal_contract(
        {"id": "tensology:194", "title": "Review Payfast", "description": "Audit checkout",
         "tasks": [{"title": "Inspect checkout"}, {"title": "Run tests"}]},
        thread_id=31, project_id=2,
    )
    assert validate_trust_contract(proposal) == []
    assert "Inspect checkout" in proposal["goal"] and proposal["source"] == "incoming_proposal"
    assert proposal["project_id"] == 2 and proposal["thread_id"] == 31


def test_dispatch_work_item_and_start_workflow_run_block_invalid_contract(monkeypatch):
    from distr.core.workflow import work_dispatch
    from distr.core.workflow.dispatcher.run_start import start_workflow_run

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    monkeypatch.setattr(
        work_dispatch, "_resolve_scope",
        lambda **kwargs: {
            "title": "Fixture workflow", "project_id": 7, "board_id": None,
            "board_provider": None, "board_key": None, "board_ticket_key": None,
            "board_ticket_title": None, "board_ticket_lane": None,
        },
    )
    invalid = {"trust_contract": {"schema": 1}}
    dispatched = work_dispatch.dispatch_work_item(
        workflow_id=5, context="Fix the thing", run_metadata=invalid,
    )
    assert dispatched["status"] == "blocked" and dispatched["code"] == "trust_gate_denied"
    assert "trust contract" in dispatched["error"].lower()

    started = start_workflow_run(5, context="Fix the thing", run_metadata=invalid)
    assert started["status"] == "blocked" and started["code"] == "trust_gate_denied"
    assert "trust contract" in started["error"].lower()


def test_trust_health_route_is_registered_and_reports_mode(monkeypatch, tmp_path):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from distr.gui.web.routes.development.threads import register_routes

    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "shadow")
    app, router = FastAPI(), APIRouter()
    register_routes(router, None)
    app.include_router(router)
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/workflows/studio/trust/health" in paths
    response = TestClient(app).get("/workflows/studio/trust/health")
    assert response.status_code == 200
    assert response.json()["mode"] == "shadow"
