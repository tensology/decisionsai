"""Spec 04 packet, checker execution, and fixed routing regressions (local only)."""
from types import SimpleNamespace
import hashlib
import json
import shlex

import pytest

from distr.core.kanban import validation
from distr.core.project_cli_backends.model_policy import select_checker_model, apply_auto_step_role_policy
from tests.core.test_ticket_validation import evidence


@pytest.mark.parametrize("lane", ["QA", "Complete"])
@pytest.mark.parametrize("title", ["Fix the widget defect", "Add widget export"])
def test_implementation_without_canonical_packet_cannot_close(tmp_path, monkeypatch, lane, title):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
        validation.require_validation_lane(12, lane, ticket=SimpleNamespace(title=title, description=""))


def test_read_only_without_packet_still_skips(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    validation.require_validation_lane(12, "QA", ticket=SimpleNamespace(title="Read-only investigation", description=""))
    validation.require_validation_lane(12, "Complete", ticket=SimpleNamespace(
        context_notes=json.dumps({"contract": {"read_only": True}})))


@pytest.mark.parametrize("has_original_request", [True, False])
def test_read_only_verification_note_does_not_change_implementation_scope(
    tmp_path, monkeypatch, has_original_request,
):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    request = {"source_request": {"source_request_quote": "Fix missing CAPTCHA on registration."}}
    ticket = SimpleNamespace(
        title="Fix missing CAPTCHA",
        description="Production read-only verification: registration returned HTTP 200.",
        context_notes=json.dumps(request if has_original_request else {}),
    )
    with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
        validation.require_validation_lane(12, "QA", ticket=ticket)


def test_original_read_only_request_without_packet_still_skips(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    ticket = SimpleNamespace(
        title="Registration evidence",
        description="Inspect the current behavior and document any findings.",
        context_notes=json.dumps({
            "source_request": {"source_request_quote": "Run a strictly read-only audit of registration."},
        }),
    )
    validation.require_validation_lane(12, "QA", ticket=ticket)


@pytest.mark.parametrize("field", ["command", "exit_code", "timestamp_utc", "checker_identity"])
def test_checker_run_rejects_missing_execution_fields(evidence, field):
    root, packet, persist, receipt = evidence
    fields = {"command": "verify G1", "exit_code": 0, "checker_identity": "check-73", "timestamp_utc": "2026-01-01T00:00:00+00:00"}
    fields[field] = None
    reference = packet["checker"]["runs"]["G1"]
    body = json.dumps({"check": "checker_run", "result": "pass", **fields}).encode()
    (root / reference["file"]).write_bytes(body)
    reference["sha256"] = hashlib.sha256(body).hexdigest()
    persist()
    result = validation.inspect_ticket_validation(335)
    assert result["stopped_at"] == "G5" and result["state"] != "ready_for_qa"


def test_self_declared_mechanical_checks_do_not_replace_runs(evidence):
    _, packet, persist, _ = evidence
    packet["checker"].pop("runs")
    packet["checker"]["mechanical_checks_rerun"] = True
    persist()
    assert validation.inspect_ticket_validation(335)["stopped_at"] == "G5"


def test_self_declared_visual_review_does_not_replace_capture_receipt(evidence):
    _, packet, persist, _ = evidence
    packet["proof"]["captures"][0].pop("checker_run")
    persist()
    assert validation.inspect_ticket_validation(335)["stopped_at"] == "G2"


def test_checker_execution_receipts_allow_complete_gate_evaluation(evidence):
    assert validation.inspect_ticket_validation(335)["state"] == "ready_for_qa"


def test_valid_canonical_packet_preserves_completed_workflow(evidence, tmp_path, monkeypatch):
    from tests.core import workflow_e2e_harness as harness

    directory, packet, persist, _ = evidence
    original_seed, original_assert = harness.seed_board_ticket_project, harness.assert_run_terminal
    monkeypatch.setattr(validation, "ticket_evidence_dir", lambda ticket_id: directory)
    def seed(*args, **kwargs):
        ids = original_seed(*args, **kwargs)
        packet.update({key: ids[key] for key in ("ticket_id", "board_id", "project_id")})
        reference = packet["launch"]["runtime"]
        runtime = json.loads((directory / reference["file"]).read_text())
        runtime["ticket_id"] = ids["ticket_id"]
        runtime["sessions"][0].update({key: ids[key] for key in ("ticket_id", "board_id", "project_id")})
        body = json.dumps(runtime).encode()
        (directory / reference["file"]).write_bytes(body)
        reference["sha256"] = hashlib.sha256(body).hexdigest()
        persist()
        return ids
    def completed(*args, **kwargs):
        kwargs["expect_status"] = "completed"
        return original_assert(*args, **kwargs)
    monkeypatch.setattr(harness, "seed_board_ticket_project", seed)
    monkeypatch.setattr(harness, "assert_run_terminal", completed)
    result = harness.start_preset_run(harness.make_factory(tmp_path), tmp_path, "article-from-ticket")
    assert result["terminal"]["run"].status == "completed"
    assert validation.inspect_ticket_validation(result["ticket_id"])["state"] == "ready_for_qa"


@pytest.mark.parametrize("flags,lines,risk,worker,gate,expected", [
    ({}, 300, False, "openai", "", "deepseek-v4.1-flash:cloud"),
    ({}, 301, False, "openai", "", "claude-sonnet-4-5"),
    ({}, 0, True, "anthropic", "", "gpt-5.2"),
    ({"visual": True}, 0, False, "openai", "", "claude-sonnet-4-5"),
    ({"visual": True}, 0, False, "anthropic", "", "gpt-5.2"),
    ({}, 0, False, "deepseek", "", "gpt-5.2"),
    ({}, 0, False, "openai", "G2c", "claude-sonnet-4-5"),
    ({}, 0, False, "openai", "G3", "claude-sonnet-4-5"),
    ({}, 0, False, "openai", "G5", "claude-sonnet-4-5"),
])
def test_checker_escalation_is_deterministic(flags, lines, risk, worker, gate, expected):
    route = select_checker_model(flags, lines, high_risk_path=risk, worker_provider=worker, gate=gate)
    assert route["model"] == expected
    assert route["model_provider"] != worker


def test_checker_choice_uses_g1_flags_and_diff_in_actual_role_router():
    route = apply_auto_step_role_policy(
        {}, config={"model_policy": {"auto_route_models": True}, "g1_contract": {"visual": True}, "diff_lines": 301},
        step_role="review", prior_role_routes={"implementation": {"model_provider": "openai"}}, settings={},
    )
    assert route["model_provider"] == "anthropic"
    assert route["model"] == "claude-sonnet-4-5"


def test_actual_test_counts_are_distinct_from_test_file_counts(evidence):
    _, packet, persist, receipt = evidence
    packet["proof"]["revert_check"] = receipt(
        "revert_test", base_commit=packet["base_commit"], fix_commit=packet["head_commit"],
        suite_total=2, suite_passed=True, relevant_test_files=["one-file"],
        suite_test_names=["case-a", "case-b"], named_failed_when_reverted=["case-a"],
    )
    persist()
    assert validation.inspect_ticket_validation(335)["state"] == "ready_for_qa"


def test_coordination_routes_contract_visual_checker_to_different_provider(monkeypatch):
    from distr.core.workflow.coordination_plan import build_run_coordination_plan
    from tests.core.test_workflow_coordination_plan import _workflow, _fake_role_policy

    monkeypatch.setattr("distr.core.project_cli_backends.model_policy.apply_auto_step_role_policy", _fake_role_policy)
    plan = build_run_coordination_plan(_workflow(adaptive=False), {
        "execution_route": {"model_provider": "openai"}, "g1_contract": {"visual": True},
        "diff_lines": 301,
    }, settings={"vision_llm_provider": "ollama", "vision_llm_model": "same-provider"})
    route = plan["assignments"]["13"]["primary_route"]
    assert route["model_provider"] == "openai"  # worker fixture uses Ollama
    assert route["model"] == "gpt-5.2"
    assert route["evidence_capabilities"] == ["vision"]


@pytest.mark.parametrize("flag", ["defect", "code_change"])
def test_explicit_implementation_flags_prevent_read_only_packet_bypass(tmp_path, monkeypatch, flag):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    ticket = SimpleNamespace(title="Read-only investigation", context_notes=json.dumps({"contract": {flag: True, "read_only": True}}))
    with pytest.raises(validation.ValidationBlocked):
        validation.require_validation_lane(12, "QA", ticket=ticket)


@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_existing_checker_runner_records_actual_execution_receipt(tmp_path, monkeypatch, exit_code):
    from distr.core.mempalace.selfimprove import review_gates

    calls = []
    def runner(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=exit_code, stdout=json.dumps({"result": {0: "pass", 1: "fail", 2: "blocked"}[exit_code]}))
    monkeypatch.setattr(review_gates.subprocess, "run", runner)
    packet = {"checker": {"session_id": "checker-session"}}
    status = review_gates._script("enforce_5_claims.py", ["synthetic"], 30, directory=tmp_path, packet=packet, gate="G4")
    reference = packet["checker"]["runs"]["G4"]
    receipt = json.loads(validation._artifact(tmp_path, reference).read_bytes())
    assert receipt["command"] == shlex.join(calls[0])
    assert receipt["exit_code"] == exit_code
    assert validation._stamp(receipt["timestamp_utc"])
    assert receipt["checker_identity"] == "checker-session"
    assert status == receipt["result"]


def test_malformed_optional_ticket_metadata_cannot_bypass_packet(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    ticket = SimpleNamespace(context_notes=json.dumps({"contract": None, "requested_execution_policy": []}))
    with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
        validation.require_validation_lane(12, "QA", ticket=ticket)


def test_worker_success_without_packet_reports_awaiting_validation(tmp_path, monkeypatch):
    from distr.core.initiative.action_handlers import run_project_cli_tasks
    from distr.core.db.kanban import KanbanTicket
    from tests.core.test_initiative_cli_lifecycle import _delivery_case, _patch_cli_dependencies

    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    real_gate = validation.require_validation_lane
    engine, session, ticket_id, lanes = _delivery_case()
    try:
        _patch_cli_dependencies(monkeypatch, session, success=True)
        monkeypatch.setattr(validation, "require_validation_lane", real_gate)
        result = run_project_cli_tasks({"ticket_ids": [ticket_id]})
        outcome = result["results"][0]
        assert outcome["worker_success"] is True and outcome["success"] is False
        assert outcome["status"] == "awaiting_validation"
        assert not result["success"] and "awaiting independent validation" in result["message"]
        assert "waiting in QA" not in result["message"]
        session.expire_all()
        assert session.get(KanbanTicket, ticket_id).lane_id == lanes["In Progress"]
    finally:
        session.close()
        engine.dispose()


def test_group_report_counts_pending_validation_separately_from_qa():
    from distr.core.initiative.action_handlers import _direct_execution_message

    message = _direct_execution_message([
        {"success": True}, {"success": False, "worker_success": True, "status": "awaiting_validation"},
    ])
    assert message == "Ready in QA: 1 of 2. Worker results awaiting independent validation: 1."


@pytest.mark.parametrize("transport", ["ollama", "openrouter"])
@pytest.mark.parametrize("model,expected_provider", [
    ("deepseek/deepseek-v4.1-flash:cloud", "openai"),
    ("openai/gpt-5.2", "anthropic"),
])
def test_checker_escalation_uses_model_vendor_behind_aggregator(transport, model, expected_provider):
    route = select_checker_model({"visual": True}, worker_provider=transport, worker_model=model)
    assert route["model_provider"] == expected_provider
