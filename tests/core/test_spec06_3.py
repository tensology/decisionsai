import contextlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core.orchestrator_user_text import humanize_orchestrator_update
from distr.core.workflow import run_control


@pytest.mark.parametrize("status,expected", [("cancelled", "cancelled (source unknown)"), ("failed", "failed"), ("incomplete", "stopped incomplete"), ("completed", "finished"), ("succeeded", "finished")])
def test_receipt_status_controls_finished(status, expected):
    text = humanize_orchestrator_update("The workflow completed. The ticket now contains the recorded result and audit evidence.", terminal_receipt={"status": status})
    assert expected in text
    if status not in {"completed", "succeeded"}:
        assert "finished" not in text


@pytest.mark.parametrize("source", ["system_timeout", "unknown"])
def test_cancel_source_recorded_without_operator(monkeypatch, source):
    run = SimpleNamespace(status="cancelled", run_data="{}")
    db = Mock()
    db.get.return_value = run
    monkeypatch.setattr(run_control, "get_session", lambda: contextlib.nullcontext(db))
    monkeypatch.setattr(run_control, "lock_control", lambda db: None)
    record = Mock(return_value=None)
    monkeypatch.setattr(run_control, "record_incomplete", record)
    monkeypatch.setattr(run_control, "publish_incomplete", Mock())
    run_control.finalize_run_control(1, "cancelled", cancel_source=source)
    assert json.loads(run.run_data)["cancel_source"] == source
    reason = record.call_args.args[-1]
    assert "operator" not in reason
    assert ("source unknown" if source == "unknown" else source) in reason


def test_saved_cancelled_receipt_overrides_completed_event(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from distr.core.db import Base, Chat
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
    from distr.core.workflow.chat_trace import record_chat_workflow_event
    from distr.core.chat import ChatService
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    @contextlib.contextmanager
    def session():
        with Session(engine) as db:
            yield db
            db.commit()
    monkeypatch.setattr("distr.core.db.get_session", session)
    notice = Mock()
    monkeypatch.setattr(ChatService, "append_assistant_notice", notice)
    with session() as db:
        chat = Chat(title="Scratch")
        workflow = AutoWorkflow(name="Scratch")
        db.add_all([chat, workflow])
        db.flush()
        run = AutoWorkflowRun(workflow_id=workflow.id, chat_id=chat.id, status="cancelled", run_data=json.dumps({"terminal_receipt": {"status": "cancelled", "cancel_source": "system_timeout"}}))
        db.add(run)
        db.flush()
        chat_id, run_id = chat.id, run.id
    record_chat_workflow_event(chat_id, "run_completed", status="completed", run_id=run_id, turn_id=None)
    assert "cancelled (system_timeout)" in notice.call_args.args[1]
    assert "finished" not in notice.call_args.args[1]
    engine.dispose()


def test_missing_cancel_source_uses_source_unknown(monkeypatch):
    run = SimpleNamespace(status="cancelled", run_data="{}")
    db = Mock()
    db.get.return_value = run
    monkeypatch.setattr(run_control, "get_session", lambda: contextlib.nullcontext(db))
    monkeypatch.setattr(run_control, "lock_control", lambda db: None)
    record = Mock(return_value=None)
    monkeypatch.setattr(run_control, "record_incomplete", record)
    monkeypatch.setattr(run_control, "publish_incomplete", Mock())
    run_control.finalize_run_control(1, "cancelled")
    assert json.loads(run.run_data)["cancel_source"] == "unknown"
    assert "cancelled (source unknown)" in record.call_args.args[-1]


def test_dispatcher_missing_source_step_text(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from distr.core.db import Base
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    from distr.core.workflow import dispatcher
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    @contextlib.contextmanager
    def session():
        with Session(engine) as db:
            yield db
            db.commit()
    with session() as db:
        workflow = AutoWorkflow(name="Cancellation fixture")
        db.add(workflow)
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, name="Fixture step", status="running")
        db.add(step)
        db.flush()
        run = AutoWorkflowRun(workflow_id=workflow.id, status="running", current_step_id=step.id, run_data="{}")
        db.add(run)
        db.flush()
        run_id, step_id = run.id, step.id
    monkeypatch.setattr(dispatcher, "get_session", session)
    monkeypatch.setattr(dispatcher, "_finalize_terminal_run", lambda *a, **kw: None)
    monkeypatch.setattr(dispatcher, "_cancel_linked_execution_sessions", lambda *a, **kw: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda *a, **kw: None)
    assert dispatcher.cancel_run(run_id)
    with session() as db:
        assert db.get(AutoWorkflowStep, step_id).result == "cancelled (source unknown)"
        assert json.loads(db.get(AutoWorkflowRun, run_id).run_data)["cancel_source"] == "unknown"
    engine.dispose()
