"""Orchestrator/Telegram handoff is queue-first and acknowledges immediately."""

from __future__ import annotations

from distr.core.workflow.development_harness.state import DevelopmentExecutionBusy
from distr.core.workflow import oracle_thread_handoff as handoff


def _make_thread(title="queue handoff"):
    from distr.core.workflow.development_threads import ensure_development_thread

    return int(ensure_development_thread(title=title, project_id=None, source_type="orchestrator"))


def _patch_telegram(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr("distr.core.chat_approvals.current_approval_surface", lambda: "telegram")
    monkeypatch.setattr(
        "distr.core.initiative.outcome_flow.send_telegram",
        lambda text, **kwargs: sent.append(text) or True,
    )
    return sent


def test_busy_thread_queues_instruction_without_orphan_turn_and_acks_telegram(monkeypatch):
    from distr.core.db import Chat, get_session

    tid = _make_thread()
    sent = _patch_telegram(monkeypatch)
    enqueued = []
    monkeypatch.setattr("distr.core.workflow.development_control.is_duplicate_instruction", lambda *a, **k: False)
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda chat_id, message, **kwargs: enqueued.append((chat_id, message, kwargs)) or {
            "id": 7, "chat_id": chat_id, "modified_at": "2026-12-24T10:00:00", "status": "queued",
        },
    )
    monkeypatch.setattr(
        "distr.core.workflow.queued_submissions.start_next_followup",
        lambda *a, **k: (_ for _ in ()).throw(DevelopmentExecutionBusy("Work is already running in this Development thread.")),
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands_for_id",
        lambda command_id: {"id": 7, "status": "queued"},
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands",
        lambda *a, **k: [{"id": 5, "status": "dispatching"}, {"id": 7, "status": "queued"}],
    )

    result = handoff.send_instruction_to_thread(tid, "also fix the footer spacing")

    assert enqueued and enqueued[0][0] == tid
    assert enqueued[0][2].get("command_type") == "followup"
    work_item = enqueued[0][2].get("metadata", {}).get("work_item") or {}
    assert work_item.get("id", "").startswith("wi-")
    assert work_item.get("thread_id") == tid and len(work_item.get("chunks") or []) == 1
    assert result["queued"] is True and result["started"] is False
    assert result["queue_id"] == 7 and result["position"] == 2
    assert "Queued in Development thread" in result["message"]
    assert sent and "queued in Development thread" in sent[-1] and "position 2" in sent[-1]
    with get_session() as db:
        rows = db.query(Chat).filter(Chat.parent_id == tid).all()
        assert not any(row.input == "also fix the footer spacing" for row in rows)


def test_idle_thread_starts_queued_item_and_acks_on_it(monkeypatch):
    tid = _make_thread("queue start")
    sent = _patch_telegram(monkeypatch)
    monkeypatch.setattr("distr.core.workflow.development_control.is_duplicate_instruction", lambda *a, **k: False)
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda chat_id, message, **kwargs: {"id": 8, "chat_id": chat_id, "modified_at": "rev-8", "status": "queued"},
    )
    monkeypatch.setattr(
        "distr.core.workflow.queued_submissions.start_next_followup",
        lambda *a, **k: {"started": True, "turn_id": 55},
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands_for_id",
        lambda command_id: {"id": 8, "status": "delivered"},
    )

    result = handoff.send_instruction_to_thread(tid, "tighten the header spacing")

    assert result["started"] is True and result["queued"] is False
    assert result["status"] == "started" and result["turn_id"] == 55
    assert sent and sent[-1].startswith("On it")


def test_duplicate_orchestrator_instruction_is_not_enqueued(monkeypatch):
    tid = _make_thread("queue duplicate")
    _patch_telegram(monkeypatch)
    monkeypatch.setattr("distr.core.workflow.development_control.is_duplicate_instruction", lambda *a, **k: True)
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("duplicate must not enqueue")),
    )

    result = handoff.send_instruction_to_thread(tid, "same ask twice")

    assert result["duplicate"] is True and result["started"] is False


def test_workflow_thread_instruction_uses_same_queue_and_acks(monkeypatch):
    from distr.core.workflow.development_threads import ensure_development_thread

    tid = int(ensure_development_thread(workflow_id=42, title="Workflow thread", project_id=None, source_type="orchestrator"))
    sent = _patch_telegram(monkeypatch)
    monkeypatch.setattr("distr.core.workflow.development_control.is_duplicate_instruction", lambda *a, **k: False)
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda chat_id, message, **kwargs: {"id": 9, "chat_id": chat_id, "modified_at": "rev-9", "status": "queued"},
    )
    monkeypatch.setattr(
        "distr.core.workflow.queued_submissions.start_next_followup",
        lambda *a, **k: (_ for _ in ()).throw(DevelopmentExecutionBusy("A workflow run is already active in this Development thread.")),
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands_for_id",
        lambda command_id: {"id": 9, "status": "queued"},
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands",
        lambda *a, **k: [{"id": 9, "status": "queued"}],
    )

    result = handoff.send_instruction_to_thread(tid, "adjust the workflow scope")

    assert result["queued"] is True and result["queue_id"] == 9
    assert sent and "queued in Development thread" in sent[-1]


def test_workflow_followup_starts_next_run_and_stays_queued_when_active(monkeypatch):
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
    from distr.core.workflow.development_control import enqueue_command, list_commands_for_id
    from distr.core.workflow.development_harness.state import DevelopmentExecutionBusy
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.queued_submissions import start_next_followup

    with get_session() as db:
        wf = AutoWorkflow(name="Queued workflow", workflow_type="project_cli", status="active")
        db.add(wf)
        db.commit()
        workflow_id = int(wf.id)

    tid = int(ensure_development_thread(workflow_id=workflow_id, title="Workflow queue", project_id=None, source_type="orchestrator"))
    command = enqueue_command(tid, "advance the workflow", source="orchestrator", command_type="followup")

    # An active workflow run keeps the queued instruction waiting.
    with get_session() as db:
        run = AutoWorkflowRun(workflow_id=workflow_id, chat_id=tid, status="running")
        db.add(run)
        db.commit()
        run_id = int(run.id)
    try:
        start_next_followup(tid, int(command["id"]), command["modified_at"])
        raise AssertionError("active workflow run must keep the item queued")
    except DevelopmentExecutionBusy:
        pass
    assert list_commands_for_id(int(command["id"]))["status"] == "queued"

    # After completion, the queued instruction starts as the next workflow run.
    with get_session() as db:
        db.get(AutoWorkflowRun, run_id).status = "completed"
        db.commit()
    monkeypatch.setattr(
        "distr.core.workflow.relaunch_guard.relaunch_decision",
        lambda *a, **k: {"allow": True, "inherit": {}, "previous_run_id": None, "notice": ""},
    )
    dispatched = []
    monkeypatch.setattr(
        "distr.core.workflow.work_dispatch.dispatch_work_item",
        lambda **kwargs: dispatched.append(kwargs) or {"run_id": 77, "turn_id": 88, "status": "started"},
    )

    result = start_next_followup(tid, int(command["id"]), command["modified_at"])

    assert result["started"] is True and result["run_id"] == 77 and result["turn_id"] == 88
    assert dispatched and dispatched[0]["workflow_id"] == workflow_id
    assert dispatched[0]["context"] == "advance the workflow" and dispatched[0]["save_prompt"] is True
    assert list_commands_for_id(int(command["id"]))["status"] == "delivered"
