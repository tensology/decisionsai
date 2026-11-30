"""Offline regressions for the final packet audit."""
import hashlib
import json
from contextlib import contextmanager
from types import SimpleNamespace
from datetime import datetime, timezone

import pytest

from distr.core.kanban import validation
from distr.core.kanban import closeout
from distr.core.kanban import landing_actions
from tests.core.test_ticket_validation import evidence
from tests.core.test_enforcement_scripts import run_script

AUTHENTICATED_CHECKER = validation._authenticated_checker
TRUSTED_LAUNCH = validation._check_trusted_launch
RERUN_CLOSEOUT = closeout.rerun_closeout
ACTUAL_CHANGE = validation._check_actual_change
AUTHENTICATED_MECHANICAL = validation._authenticated_mechanical
AUTHENTICATE_ACTIONS = landing_actions.authenticate_actions
AUTHENTICATE_ACCEPTANCE = validation._authenticate_acceptance
AUTHENTICATE_REPRODUCTION = validation._authenticate_reproduction
AUTHENTICATE_CAPTURE = validation._authenticate_capture


def replace(root, reference, value):
    raw = value.encode() if isinstance(value, str) else json.dumps(value).encode()
    (root / reference["file"]).write_bytes(raw)
    reference["sha256"] = hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("problem", [None, "unstructured", "wrong_environment", "out_of_order", "missing_snapshot"])
def test_drift_reconciliation_binds_candidate_environment_preservation_and_order(evidence, problem):
    root, packet, _, _ = evidence
    reference = {"file": "reconciliation.json"}
    saved = {"file": "preserved-production.txt"}
    replace(root, saved, "The synthetic preserved production value.")
    note = {"head_commit": packet["head_commit"], "environments": packet["contract"]["land_on"],
            "production_snapshot": saved, "repository_diff": saved, "revert": saved,
            "sequence": [{"action": "preserve production", "timestamp_utc": "2026-01-01T00:00:00+00:00", "evidence": saved},
                         {"action": "reconcile repository", "timestamp_utc": "2026-01-01T00:01:00+00:00", "evidence": saved}]}
    if problem == "unstructured":
        note = "Production was reconciled."
    elif problem == "wrong_environment":
        note["environments"] = ["different"]
    elif problem == "out_of_order":
        note["sequence"].reverse()
    elif problem == "missing_snapshot":
        note.pop("production_snapshot")
    replace(root, reference, note)
    packet["landed"].update(drift_found=True, reconciliation=reference)
    if problem:
        with pytest.raises((ValueError, AttributeError)):
            validation._g3(root, packet)
    else:
        validation._g3(root, packet)


def test_readonly_keeps_change_and_suite_proof_but_skips_reproduction_and_eyes(evidence):
    root, packet, _, _ = evidence
    packet["contract"].update(read_only=True, land_on=[])
    packet["proof"].pop("captures")
    packet["proof"].pop("before_reproduction")
    packet["proof"].pop("after_reproduction")
    validation._g2(root, packet)
    packet["proof"].pop("revert_check")
    with pytest.raises(validation.EvidenceMissing):
        validation._g2(root, packet)


def test_report_cannot_claim_a_different_environment(evidence):
    root, packet, _, receipt = evidence
    inputs = packet["report"]["inputs"]
    claims = {"status": "complete", "items": [{"id": "1", "state": "done", "live": True,
                                                "environment": "production"}]}
    replace(root, inputs["claims"], claims)
    replace(root, packet["report"]["artifact"], validation.render_report(claims))
    packet["report"]["claims_check"] = receipt(
        "claims", run_status="completed", contradictions=[],
        input_sha256={key: ref["sha256"] for key, ref in inputs.items()},
    )
    with pytest.raises(ValueError, match="named environment"):
        validation._g4(root, packet)
    checked = run_script(5, [root / inputs[key]["file"] for key in ("claims", "ancestry", "deploy", "run")], 1)
    assert checked["contradictions"] == [{"id": 1, "rule": "live_requires_named_environment_read"}]


def test_checked_claims_do_not_license_unrelated_human_prose(evidence):
    root, packet, _, _ = evidence
    replace(root, packet["report"]["artifact"], "Everything deployed to production.\n")
    with pytest.raises(ValueError, match="human report differs"):
        validation._g4(root, packet)


def test_missing_artifact_records_attempt_and_specific_mechanical_remedy(evidence):
    root, packet, _, _ = evidence
    (root / packet["proof"]["diff"]["file"]).unlink()
    result = validation.inspect_ticket_validation(335)
    assert result["stopped_at"] == "G2"
    assert result["retrieval_attempts"] == [{"operation": "read_local_artifact", "file": "diff",
                                               "attempted": True, "outcome": "unavailable_or_changed"}]
    assert result["needs_owner_decision"] is False
    assert result["remedy"] == "Restore the unchanged diff artifact in this ticket's evidence packet."


def test_report_redacts_paths_and_secrets_but_keeps_skip_reason():
    report = validation.render_report({"status": "complete", "items": [
        {"id": "2", "state": "skipped", "live": False,
         "reason": "Awaiting review of /Users/paul/client/report.pdf"}], "for_owner": "Review the capture."})
    assert "/Users/paul" not in report
    assert "skipped; not live; Awaiting review of [local path]" in report
    assert "For the owner: Review the capture." in report


@pytest.mark.parametrize("problem", [None, "stitched_quote", "wrong_message", "changed_ingestion"])
def test_telegram_quote_matches_one_original_ingested_message(evidence, problem):
    root, packet, _, _ = evidence
    source = packet["source"]
    telegram = {"intake_uid": "fixture-intake", "thread_id": "topic-1", "batch_id": "batch-1",
                "message_ids": ["11", "12"], "source_messages": [
                    {"message_id": "11", "text": "Fix the widget.", "input_type": "text"},
                    {"message_id": "12", "text": "Keep the button.", "input_type": "text"}]}
    if problem == "stitched_quote":
        telegram["source_messages"][0]["text"] = "Fix the"
        telegram["source_messages"][1]["text"] = "widget."
    if problem == "wrong_message":
        telegram["source_messages"][0]["message_id"] = "99"
    record = json.loads((root / source["turn_record"]["file"]).read_bytes())
    record["params"] = json.dumps({"telegram_source": telegram})
    replace(root, source["turn_record"], record)
    intake = {"intake_uid": "fixture-intake", "metadata": {"telegram_source": telegram}}
    if problem == "changed_ingestion":
        intake["intake_uid"] = "different-intake"
    reference = {"file": "telegram-intake.json"}
    replace(root, reference, intake)
    source["telegram_intake"] = reference
    if problem:
        with pytest.raises(ValueError, match="Telegram"):
            validation._check_source_turn(root, packet)
    else:
        validation._check_source_turn(root, packet)


def test_declared_fresh_checker_cannot_replace_real_execution(evidence):
    root, packet, _, _ = evidence
    with pytest.raises(ValueError, match="actual independent checker execution"):
        AUTHENTICATED_CHECKER(root, packet)


@pytest.mark.parametrize("problem", [None, "same_vendor", "wrong_commit", "worker_transcript"])
def test_checker_authenticates_actual_completed_db_route_and_context(evidence, monkeypatch, problem):
    root, packet, persist, _ = evidence
    checker = packet["checker"]
    checker.update(execution_session_id=99, provider="anthropic")
    packet["worker"]["provider"] = "openai"
    persist()
    snapshot = {"file": "judgment-input.json"}
    replace(root, snapshot, validation.judgment_input(packet))
    context = {"canonical_packet": snapshot, "head_commit": packet["head_commit"]}
    if problem == "worker_transcript":
        context["worker_transcript"] = "untrusted narrative"
    outcome = {"judgment": "pass", "citations": checker["citations"], "head_commit": packet["head_commit"]}
    if problem == "wrong_commit":
        outcome["head_commit"] = "c" * 40
    candidate = SimpleNamespace(id=99, ticket_id=335, project_id=packet["project_id"],
        route_type="validation_judgment", status="completed", completed_at=object(),
        input_packet=json.dumps(context), output_packet=json.dumps(outcome),
        route_backend="pi", selected_model="gpt-5.2" if problem == "same_vendor" else "claude-sonnet-4-5")
    worker = SimpleNamespace(id=6, route_backend="codex", selected_model="gpt-5.2")

    @contextmanager
    def database():
        yield SimpleNamespace(get=lambda cls, identity: candidate if identity == 99 else worker)

    monkeypatch.setattr("distr.core.db.get_session", database)
    if problem:
        with pytest.raises(ValueError):
            AUTHENTICATED_CHECKER(root, packet)
    else:
        AUTHENTICATED_CHECKER(root, packet)


@pytest.mark.parametrize("problem", [None, "lowered_flag", "omitted_literal", "redacted_source"])
def test_launch_uses_db_owned_contract_and_full_original_literals(evidence, monkeypatch, problem):
    root, packet, _, _ = evidence
    from distr.core.kanban import canonical_launch
    contract = json.loads(json.dumps(packet["contract"]))
    captured = {key: packet[key] for key in ("ticket_id", "board_id", "project_id", "source")}
    captured.update(contract=contract, literals=["Fix the widget."])
    packet["contract"]["request_literals"] = ["Fix the widget."]
    if problem == "lowered_flag":
        packet["contract"]["visual"] = False
    elif problem == "omitted_literal":
        packet["contract"]["request_literals"] = []
    elif problem == "redacted_source":
        captured["source"]["redacted"] = True

    @contextmanager
    def database():
        yield object()

    monkeypatch.setattr("distr.core.db.get_session", database)
    monkeypatch.setattr(canonical_launch, "read_canonical_launch", lambda *args: captured)
    if problem:
        with pytest.raises(ValueError):
            TRUSTED_LAUNCH(root, packet)
    else:
        TRUSTED_LAUNCH(root, packet)


@pytest.mark.parametrize("blocked", [False, "G2", "G3", "G4"])
def test_mandatory_runner_uses_fresh_scratch_and_records_actual_claims_process(evidence, monkeypatch, blocked):
    from distr.core.mempalace.selfimprove import review_gates

    root, packet, persist, _ = evidence
    packet["contract"]["defect"] = False
    persist()
    rows, seen = [], []

    class Database:
        def query(self, cls):
            return self

        def filter_by(self, **filters):
            return self

        def all(self):
            return [row for row in rows if row.status == "completed"]

        def add(self, row):
            row.id = len(rows) + 900
            rows.append(row)

        def commit(self):
            pass

        def get(self, cls, identity):
            return next(row for row in rows if row.id == identity)

    @contextmanager
    def database():
        yield Database()

    def suite(scratch, candidate, replay):
        assert scratch != root and scratch.is_dir()
        seen.append(scratch)
        observation = scratch / "observed-before.json"
        observation.write_text(json.dumps({"result": "fail", "exit_code": 1}))
        candidate["proof"]["reproduction_replay"] = {"before": {
            "file": observation.name, "sha256": hashlib.sha256(observation.read_bytes()).hexdigest()}}
        if blocked != "G2":
            candidate["checker"]["runs"]["G2"] = validation.record_checker_run(
                scratch, "synthetic suite process", SimpleNamespace(returncode=0, stdout=json.dumps({
                    "result": "pass", "clean_candidate_before": True,
                    "base_commit": packet["base_commit"], "fix_commit": packet["head_commit"]})),
                candidate["checker"]["session_id"])
        return "blocked" if blocked == "G2" else "pass"

    monkeypatch.setattr(closeout, "get_session", database)
    monkeypatch.setattr(review_gates, "_replay_config", lambda *args: {})
    monkeypatch.setattr(review_gates, "_g2", suite)
    def ancestry(scratch, candidate, replay):
        candidate["checker"]["runs"]["G3"] = validation.record_checker_run(
            scratch, "synthetic ancestry process", SimpleNamespace(returncode=0, stdout="{}"),
            candidate["checker"]["session_id"])
        return "blocked" if blocked == "G3" else "pass"
    monkeypatch.setattr(review_gates, "_g3", ancestry)
    def criteria(scratch, candidate, replay):
        raw = json.dumps({"check": "criterion", "criterion_id": "1", "head_commit": packet["head_commit"],
                         "command": "verify widget", "exit_code": 0, "result": "pass", "environment": "dev",
                         "configuration_sha256": {}, "confinement": "os_scratch_only",
                         "started_at_utc": "2026-01-01T00:00:00+00:00", "completed_at_utc": "2026-01-01T00:00:00+00:00"}).encode()
        file = scratch / "criterion-replay.json"
        file.write_bytes(raw)
        candidate["proof"]["criteria_replay"] = {"1": {"file": file.name, "sha256": hashlib.sha256(raw).hexdigest()}}
        return "blocked" if blocked == "G4" else "pass"
    monkeypatch.setattr(review_gates, "_criteria", criteria)
    if blocked:
        with pytest.raises(validation.ValidationBlocked, match=blocked):
            RERUN_CLOSEOUT(root, packet)
        assert rows[0].status == "blocked"
        failed = json.loads(rows[0].output_packet)
        assert failed["reproductions"]["before"]["exit_code"] == 1
        if blocked == "G4":
            assert failed["criteria"]["1"]["result"] == "pass"
    else:
        RERUN_CLOSEOUT(root, packet)
        RERUN_CLOSEOUT(root, packet)
        assert len(rows) == 1 and len(seen) == 1
        result = json.loads(rows[0].output_packet)
        assert result["gates"] == dict.fromkeys(("G1", "G2", "G3", "G4"), "pass")
        actual = result["process_receipts"]["G4"]
        assert actual["exit_code"] == 0 and "enforce_5_claims.py" in actual["command"]
        assert packet["checker"]["session_id"] == f"mechanical-{rows[0].id}"
        assert set(packet["checker"]["runs"]) == {"G1", "G2", "G3", "G4"}
        for reference in packet["checker"]["runs"].values():
            validation._artifact(root, reference)
        monkeypatch.setattr("distr.core.db.get_session", database)
        AUTHENTICATED_MECHANICAL(root, packet)
        result["input_sha256"] = "0" * 64
        rows[0].output_packet = json.dumps(result)
        with pytest.raises(ValueError, match="mechanical receipt"):
            AUTHENTICATED_MECHANICAL(root, packet)
    assert seen and all(not path.exists() for path in seen)


@pytest.mark.parametrize("problem", [None, "false_base", "out_of_scope", "dirty_overwrite", "missing_backup",
                                     "execution_worktree", "source_overwrite"])
def test_actual_scope_binds_launch_base_dirty_content_and_backups(evidence, tmp_path, monkeypatch, problem):
    from distr.core.kanban import canonical_launch
    from distr.core.project_cli_backends import model_policy

    root, packet, _, _ = evidence
    repository = tmp_path / "source"
    repository.mkdir()
    (repository / "widget.py").write_text("original dirty content")
    digest = hashlib.sha256((repository / "widget.py").read_bytes()).hexdigest()
    proof = packet["proof"]
    replace(root, proof["diff"], "actual diff")
    replace(root, proof["status_before"], " M widget.py\0")
    replace(root, proof["status_after"], " M widget.py\0")
    backup = {"file": "original-backup", "path": "widget.py"}
    replace(root, backup, "original dirty content")
    proof["backups"] = [backup]
    captured = {"contract": {"allowed_paths": ["widget.py"]}, "baseline": {
        "head_commit": packet["base_commit"], "status": proof["status_before"], "diff": proof["diff"],
        "file_hashes": {"widget.py": digest}}}
    if problem == "false_base":
        packet["base_commit"] = "e" * 40
    elif problem == "out_of_scope":
        captured["contract"]["allowed_paths"] = ["other.py"]
    elif problem == "dirty_overwrite":
        (repository / "widget.py").write_text("overwritten")
    elif problem == "missing_backup":
        proof["backups"] = []
    if problem in {"execution_worktree", "source_overwrite"}:
        worktree = tmp_path / "execution"
        worktree.mkdir()
        (worktree / "widget.py").write_text("original dirty content")
        captured["execution_root"] = str(worktree)
        captured["source_baseline"] = dict(captured["baseline"])
        if problem == "source_overwrite":
            (repository / "widget.py").write_text("overwritten outside the build worktree")

    @contextmanager
    def database():
        yield SimpleNamespace(get=lambda *args: SimpleNamespace(folder_location=str(repository)))

    def run(command, **kwargs):
        if "--git-common-dir" in command:
            output = b"/tmp/canonical-common-dir"
        elif "status" in command:
            output = b" M widget.py\0"
        elif "ls-files" in command:
            output = b""
        elif "--name-only" in command:
            output = b"widget.py\0"
        else:
            output = b"actual diff"
        return SimpleNamespace(stdout=output, returncode=0)

    monkeypatch.setattr("distr.core.db.get_session", database)
    monkeypatch.setattr(canonical_launch, "read_canonical_launch", lambda *args: captured)
    monkeypatch.setattr(model_policy, "checker_diff_evidence", lambda *args: {
        "paths": ["widget.py"], "high_risk_path": False, "diff_lines": 2})
    monkeypatch.setattr(validation.subprocess, "run", run)
    if problem and problem != "execution_worktree":
        with pytest.raises(ValueError):
            ACTUAL_CHANGE(root, packet)
    else:
        assert ACTUAL_CHANGE(root, packet)["paths"] == ["widget.py"]


@pytest.mark.parametrize("blocked", [False, True])
def test_lane_boundary_runs_mechanical_then_actual_judgment_before_qa(evidence, monkeypatch, blocked):
    calls, authenticated = [], []

    def checker(*args):
        if not authenticated:
            raise ValueError("No actual judgement session yet.")

    def mechanical(*args):
        calls.append("mechanical")
        if blocked:
            raise validation.ValidationBlocked("G2: actual process could not complete.")

    def judgment(directory, packet):
        calls.append("judgment")
        authenticated.append(True)
        return packet

    monkeypatch.setattr(validation, "_authenticated_checker", checker)
    monkeypatch.setattr(closeout, "rerun_closeout", mechanical)
    monkeypatch.setattr("distr.core.kanban.judgment.ensure_judgment", judgment)
    if blocked:
        with pytest.raises(validation.ValidationBlocked, match="G2"):
            validation.require_validation_lane(335, "QA")
        assert calls == ["mechanical"]
    else:
        validation.require_validation_lane(335, "QA")
        assert calls == ["mechanical", "judgment"]


@pytest.mark.parametrize("problem", [None, "late_approval", "changed_config", "omitted_event", "vague_owner", "early_read",
                                     "interaction", "tampered_interaction", "late_interaction"])
def test_landed_actions_bind_real_start_approval_config_and_post_action_read(evidence, monkeypatch, problem):
    root, packet, _, _ = evidence
    from distr.core.db import Chat
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.orchestrator import OrchestratorEvent
    from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep

    approved = datetime(2025, 12, 31, 23, 59, 57, tzinfo=timezone.utc)
    started = datetime(2025, 12, 31, 23, 59, 58, tzinfo=timezone.utc)
    completed = datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    action = {"action": "deploy", "environment": "dev", "head_commit": packet["head_commit"], "owner_turn_id": 77}
    if problem in {"interaction", "tampered_interaction", "late_interaction"}:
        action.pop("owner_turn_id")
    step = SimpleNamespace(id=55, workflow_id=11, action_type="run_command", step_type="run_command",
                           instruction="synthetic deployment", config=json.dumps({"live_action": action}),
                           validation_type="none", validation_prompt="")
    event = SimpleNamespace(id=88, run_id=44, step_id=55, project_id=packet["project_id"], created_at=started,
        payload=json.dumps({"live_action": action, "step_input_sha256": landing_actions.step_input_digest(step),
                            "orchestration": {"subtype": "workflow_step_started"}}))
    run = SimpleNamespace(id=44, workflow_id=11, ticket_id=335, board_id=2,
                          run_data=json.dumps({"project_id": packet["project_id"]}))
    ticket = SimpleNamespace(source_chat_id=42)
    turn = SimpleNamespace(is_hidden=False, parent_id=42, created_date=approved,
                           input=f"Deploy ticket #335 to dev at {packet['head_commit']}")
    result = SimpleNamespace(created_at=completed)
    packet["landed"]["actions"] = [{"event_id": 88, "owner_turn_id": 77}]
    interaction = {"run_id": 44, "step_id": 55, "kind": "pre_execution_approval", "status": "resolved",
                   "resolved_action": "approve", "resolver_id": "paul", "response_source": "ui",
                   "resolved_at": approved.timestamp(), "scope_json": json.dumps({
                       "owner": {"id": 44, "ticket_id": 335, "board_id": 2, "context": {"project_id": packet["project_id"]}},
                       "checkpoint": {"step_id": 55, "step_input": landing_actions.step_input_digest(step)}})}
    if problem in {"interaction", "tampered_interaction", "late_interaction"}:
        packet["landed"]["actions"] = [{"event_id": 88, "interaction_id": 66}]
        if problem == "tampered_interaction":
            saved = json.loads(interaction["scope_json"])
            saved["checkpoint"]["step_input"] = "0" * 64
            interaction["scope_json"] = json.dumps(saved)
        if problem == "late_interaction":
            interaction["resolved_at"] = completed.timestamp()
    if problem == "late_approval":
        turn.created_date = datetime(2026, 1, 1, tzinfo=timezone.utc)
    elif problem == "changed_config":
        step.instruction = "different deployment command"
    elif problem == "omitted_event":
        packet["landed"]["actions"] = [{"event_id": 89, "owner_turn_id": 77}]
    elif problem == "vague_owner":
        turn.input = "Go"
    elif problem == "early_read":
        result.created_at = datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc)

    class Database:
        def get(self, cls, identity):
            return {Chat: turn, KanbanTicket: ticket, AutoWorkflowRun: run, AutoWorkflowStep: step}[cls]

        def query(self, cls):
            self.cls = cls
            return self

        def filter_by(self, **kwargs):
            return self

        def order_by(self, *args):
            return self

        def first(self):
            return result

        def __iter__(self):
            return iter([event])

        def execute(self, *args):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(
                all=lambda: [interaction] if problem == "interaction" else [], first=lambda: interaction))

    @contextmanager
    def database():
        yield Database()

    monkeypatch.setattr(landing_actions, "get_session", database)
    if problem not in {None, "interaction"}:
        with pytest.raises(ValueError):
            AUTHENTICATE_ACTIONS(root, packet)
    else:
        AUTHENTICATE_ACTIONS(root, packet)
        assert landing_actions.has_approved_live_step(Database(), run, {
            "id": step.id, "config": {"live_action": action}, "step_input_sha256": landing_actions.step_input_digest(step)})


def test_actual_dispatcher_does_not_reuse_stale_step_number_for_live_action(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from distr.core.db import Base
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    from distr.core.workflow.dispatcher import StepDispatcher
    from tests.core.test_requested_pre_execution_approval import _session

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with _session(factory) as db:
            workflow = AutoWorkflow(name="Synthetic live approval")
            db.add(workflow)
            db.flush()
            step = AutoWorkflowStep(workflow_id=workflow.id, name="Deploy synthetic", action_type="run_command",
                config=json.dumps({"live_action": {"action": "deploy", "environment": "dev", "head_commit": "b" * 40}}))
            db.add(step)
            db.flush()
            run = AutoWorkflowRun(workflow_id=workflow.id, ticket_id=123, status="running", current_step_id=step.id,
                run_data=json.dumps({"project_id": 7, "approved_pre_execution_steps": [step.id]}))
            db.add(run)
            db.flush()
            run_id, step_id = run.id, step.id
        monkeypatch.setattr("distr.core.workflow.dispatcher.get_session", lambda: _session(factory))
        monkeypatch.setattr("distr.core.workflow.dispatcher.record_workflow_chat_event", lambda *a, **k: None)
        monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement.notify_ticket_workflow_progress", lambda **k: None)
        monkeypatch.setattr("distr.core.orchestrator.emit_approval_event", lambda **k: None)
        dispatcher = StepDispatcher()
        actual = dispatcher._load_step(step_id)
        assert actual["step_input_sha256"]
        assert dispatcher._enter_requested_pre_execution_gate(actual, run_id) is True
        with _session(factory) as db:
            pending = db.get(AutoWorkflowRun, run_id)
            assert pending.status == "waiting"
            assert "Approve deploy to dev at " in json.loads(pending.run_data)["waiting_prompt"]
    finally:
        engine.dispose()


@pytest.mark.parametrize("problem", ["forged_launch", "unapproved_action", "different_failed_gate", "accepted_gate"])
def test_owner_override_cannot_bypass_trusted_source_action_or_other_gate(evidence, monkeypatch, problem):
    from tests.core.test_ticket_validation import owner_turn

    _, packet, persist, receipt = evidence
    packet["landed"]["ancestry"] = receipt("ancestry", result="fail", fix_commit=packet["head_commit"],
                                              main_head="c" * 40, is_ancestor=False)
    persist()
    validation.record_ticket_acceptance(335, board_id=2, project_id=7, source_chat_id=73,
        turn=owner_turn("Accept ticket #335 with G3 failed"), gate="G3")

    def reject(*args):
        raise validation.ValidationBlocked("Untrusted evidence.")

    if problem == "forged_launch":
        monkeypatch.setattr(validation, "_check_trusted_launch", reject)
    elif problem == "unapproved_action":
        monkeypatch.setattr(landing_actions, "authenticate_actions", reject)
    else:
        def stopped(*args):
            error = validation.ValidationBlocked("Actual independent gate failed.")
            error.gate = "G3" if problem == "accepted_gate" else "G2"
            raise error
        monkeypatch.setattr(closeout, "rerun_closeout", stopped)
    if problem == "accepted_gate":
        validation.require_validation_lane(335, "Complete", previous_lane="In Progress")
    else:
        with pytest.raises(validation.ValidationBlocked):
            validation.require_validation_lane(335, "Complete", previous_lane="In Progress")


@pytest.mark.parametrize("problem", [None, "missing_turn", "wrong_thread", "generated", "hidden"])
def test_acceptance_file_cannot_invent_actual_owner_authority(evidence, monkeypatch, problem):
    from distr.core.db import Chat

    _, packet, _, _ = evidence
    words = "Accept ticket #335 with G3 failed"
    turn = SimpleNamespace(input=words, parent_id=42, is_hidden=False, params="{}",
                           created_date=datetime(2026, 1, 1, tzinfo=timezone.utc))
    if problem == "missing_turn":
        turn = None
    elif problem == "wrong_thread":
        turn.parent_id = 99
    elif problem == "generated":
        turn.params = json.dumps({"generated": True})
    elif problem == "hidden":
        turn.is_hidden = True

    @contextmanager
    def database():
        yield SimpleNamespace(get=lambda cls, identity: turn if cls is Chat else SimpleNamespace(source_chat_id=42))

    monkeypatch.setattr("distr.core.db.get_session", database)
    acceptance = {"turn_id": 77, "words": words, "gate": "G3", "accepted_at_utc": "2026-01-01T00:00:00+00:00"}
    if problem:
        with pytest.raises(ValueError):
            AUTHENTICATE_ACCEPTANCE(packet, acceptance)
    else:
        AUTHENTICATE_ACCEPTANCE(packet, acceptance)


@pytest.mark.parametrize("problem", [None, "dirty_candidate", "dirty_snapshot", "wrong_scope", "wrong_command", "wrong_output", "wrong_image", "early_capture", "forged_capture"])
def test_proof_uses_actual_process_and_capture_events(evidence, monkeypatch, problem):
    from distr.core.db.kanban import ProjectExecutionEvent

    root, packet, _, _ = evidence
    reproduction = packet["proof"]["after_reproduction"]
    reproduction["process_event_id"] = 1
    capture = packet["proof"]["captures"][0]
    capture.update(capture_event_id=2, environment="dev")
    worker = SimpleNamespace(id=6, ticket_id=335, project_id=packet["project_id"])
    process = {"source": "project_tool", "command": "verify widget", "commit": packet["head_commit"],
               "clean_candidate_before": True, "clean_candidate_after": True,
               "environment": "dev", "environment_kind": "dev", "exit_code": 0,
               "started_at_utc": "2026-01-01T00:00:00+00:00", "completed_at_utc": "2026-01-01T00:00:00+00:00",
               "output": reproduction["output"]}
    visual = {"source": "browser_bridge", "image": dict(capture["image"]), "width": 768, "height": 1024,
              "commit": packet["head_commit"], "environment": "dev", "environment_kind": "dev",
              "captured_at_utc": "2026-01-01T00:00:00+00:00", "process_event_id": 1}
    if problem == "wrong_scope":
        worker.ticket_id = 999
    elif problem == "dirty_snapshot":
        process["verification_snapshot"] = {"kind": "uncommitted_working_snapshot"}
    elif problem == "dirty_candidate":
        process["clean_candidate_after"] = False
    elif problem == "wrong_command":
        process["command"] = "true"
    elif problem == "wrong_output":
        process["output"] = {**reproduction["output"], "sha256": "0" * 64}
    elif problem == "wrong_image":
        visual["image"]["sha256"] = "0" * 64
    elif problem == "early_capture":
        process["completed_at_utc"] = "2026-01-01T00:00:01+00:00"
    elif problem == "forged_capture":
        capture["capture_event_id"] = 99
    events = {1: SimpleNamespace(session_id=6, event_type="verification_process_completed", payload=json.dumps(process)),
              2: SimpleNamespace(session_id=6, event_type="visual_capture_completed", payload=json.dumps(visual))}

    @contextmanager
    def database():
        yield SimpleNamespace(get=lambda cls, identity: events.get(identity) if cls is ProjectExecutionEvent else worker)

    monkeypatch.setattr("distr.core.db.get_session", database)
    if problem in {"dirty_candidate", "dirty_snapshot", "wrong_scope", "wrong_command", "wrong_output", "early_capture"}:
        with pytest.raises(ValueError):
            AUTHENTICATE_REPRODUCTION(root, packet, reproduction)
    else:
        AUTHENTICATE_REPRODUCTION(root, packet, reproduction)
    if problem in {"dirty_candidate", "dirty_snapshot", "wrong_scope", "wrong_command", "wrong_image", "early_capture", "forged_capture"}:
        with pytest.raises(ValueError):
            AUTHENTICATE_CAPTURE(root, packet, capture)
    else:
        AUTHENTICATE_CAPTURE(root, packet, capture)


def test_packet_disappearing_at_lane_boundary_is_a_blocker(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(validation, "inspect_ticket_validation", lambda *args, **kwargs: {
        "state": "ready_for_qa", "stopped_at": "G6",
    })
    with pytest.raises(validation.ValidationBlocked, match="Independent close-out"):
        validation.require_validation_lane(1, "QA")

