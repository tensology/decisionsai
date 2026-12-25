"""Readiness gate and batched clarification (Phase 3)."""

from __future__ import annotations

from distr.core.workflow.readiness import evaluate_readiness, has_override_wording
from distr.core.workflow.work_item import compile_work_item


def test_clear_request_is_ready_to_dispatch():
    item = compile_work_item(
        goal="Fix the footer alignment.",
        complexity="light",
        risk="low",
    )
    decision = evaluate_readiness(item)
    assert decision["action"] == "dispatch", decision
    assert decision["blocking"] == []
    assert decision["override"] is False


def test_plan_deep_work_missing_contract_fields_asks_one_batched_question():
    item = compile_work_item(
        goal="Rotate production API secrets and deploy the credentials update",
        tasks=[{"title": "Rotate secret"}, {"title": "Deploy credentials"}],
    )
    decision = evaluate_readiness(item)
    assert decision["action"] == "clarify"
    assert decision["question"].startswith("Before I start:")
    assert "acceptance criteria" in decision["question"]
    assert "constraints or non-goals" in decision["question"]
    assert "affected" not in decision["question"]  # wording is "which files or screen area"
    assert "files or screen area" in decision["question"]
    assert decision["missing"]


def test_open_question_forces_clarification_before_dispatch():
    item = compile_work_item(
        goal="Update `distr/core/report.py`.\n- [ ] report shows new total",
        open_questions=["Which report should show the new total?"],
        complexity="standard",
    )
    decision = evaluate_readiness(item)
    assert decision["action"] == "clarify"
    assert decision["question"] == "Which report should show the new total?"


def test_overrides_dispatch_with_explicit_operator_wording():
    assert has_override_wording("just do it, no more questions")
    item = compile_work_item(
        goal="Rotate production API secrets and deploy the credentials update",
        tasks=[{"title": "Rotate secret"}, {"title": "Deploy credentials"}],
    )
    decision = evaluate_readiness(item, override=True)
    assert decision["action"] == "dispatch"
    assert decision["override"] is True


def test_oracle_handoff_clarifies_plan_work_without_enqueue(monkeypatch):
    from distr.core.workflow import oracle_thread_handoff as handoff
    from distr.core.workflow.development_threads import ensure_development_thread

    tid = int(ensure_development_thread(title="Readiness clarify", project_id=None, source_type="orchestrator"))
    monkeypatch.setattr("distr.core.chat_approvals.current_approval_surface", lambda: "telegram")
    sent: list[str] = []
    monkeypatch.setattr(
        "distr.core.initiative.outcome_flow.send_telegram",
        lambda text, **kwargs: sent.append(text) or True,
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("unready work must not enqueue")),
    )

    result = handoff.send_instruction_to_thread(
        tid, "Rotate production API secrets and deploy the credentials update",
    )

    assert result["status"] == "clarification_needed" and result["queued"] is False
    assert result["readiness"]["action"] == "clarify"
    assert result["message"].startswith("Before I start:")
    assert sent and sent[-1] == result["message"]


def test_oracle_handoff_batches_vague_clarification_and_resumes_on_answer(monkeypatch):
    from distr.core.workflow import oracle_thread_handoff as handoff
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.readiness import pop_pending_clarification

    tid = int(ensure_development_thread(title="Readiness answer", project_id=None, source_type="orchestrator"))
    monkeypatch.setattr("distr.core.chat_approvals.current_approval_surface", lambda: "desktop")
    monkeypatch.setattr("distr.core.workflow.development_control.is_duplicate_instruction", lambda *a, **k: False)
    first = handoff.send_instruction_to_thread(tid, "fix it")
    assert first["status"] == "clarification_needed" and first["queued"] is False
    pending = pop_pending_clarification(tid)
    assert pending and pending["request"] == "fix it"
    from distr.core.workflow.readiness import save_pending_clarification

    save_pending_clarification(tid, request=pending["request"], question=pending["question"], surface="desktop")

    enqueued = []
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda chat_id, message, **kwargs: enqueued.append((chat_id, message, kwargs)) or {
            "id": 21, "chat_id": chat_id, "modified_at": "rev-21", "status": "queued",
        },
    )
    monkeypatch.setattr("distr.core.workflow.queued_submissions.start_next_followup", lambda *a, **k: {"started": True, "turn_id": 3})
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands_for_id",
        lambda command_id: {"id": 21, "status": "delivered"},
    )

    result = handoff.send_instruction_to_thread(tid, "the settings footer alignment")

    assert result["started"] is True
    assert enqueued and "Clarification: the settings footer alignment" in enqueued[0][1]
    assert enqueued[0][2]["metadata"]["work_item"]["goal"].startswith("fix it")


def test_oracle_handoff_override_dispatches_and_records(monkeypatch, tmp_path):
    from distr.core.workflow import oracle_thread_handoff as handoff
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.queue_metrics import load_events

    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    tid = int(ensure_development_thread(title="Readiness override", project_id=None, source_type="orchestrator"))
    monkeypatch.setattr("distr.core.chat_approvals.current_approval_surface", lambda: "desktop")
    monkeypatch.setattr("distr.core.workflow.development_control.is_duplicate_instruction", lambda *a, **k: False)
    enqueued = []
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda chat_id, message, **kwargs: enqueued.append((chat_id, message, kwargs)) or {
            "id": 22, "chat_id": chat_id, "modified_at": "rev-22", "status": "queued",
        },
    )
    monkeypatch.setattr("distr.core.workflow.queued_submissions.start_next_followup", lambda *a, **k: {"started": True, "turn_id": 4})
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands_for_id",
        lambda command_id: {"id": 22, "status": "delivered"},
    )

    result = handoff.send_instruction_to_thread(
        tid, "Rotate production API secrets and deploy the credentials update, just do it",
    )

    assert result["started"] is True
    assert enqueued
    events = load_events()
    readiness = [row for row in events if row.get("event") == "readiness_evaluated"]
    assert readiness and readiness[-1]["decision"] == "dispatch" and readiness[-1]["override"] is True


def test_queued_followup_readiness_gate_blocks_unready_item(monkeypatch):
    from distr.core.workflow.development_control import enqueue_command, list_commands_for_id
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.queued_submissions import start_next_followup

    tid = int(ensure_development_thread(title="Queued readiness gate", project_id=None, source_type="orchestrator"))
    item = compile_work_item(
        goal="Rotate production API secrets and deploy the credentials update",
        tasks=[{"title": "Rotate secret"}, {"title": "Deploy credentials"}],
        thread_id=tid,
    )
    assert item["readiness"]["evaluated"] is False
    command = enqueue_command(
        tid, "rotate production secrets and deploy", source="orchestrator", command_type="followup",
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

    assert result["started"] is False and result["status"] == "clarification_needed"
    assert result["message"].startswith("Before I start:")
    assert list_commands_for_id(int(command["id"]))["status"] == "failed"
