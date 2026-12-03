import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from distr.core.project_cli_backends.base import BackendTaskResult


@pytest.fixture(autouse=True)
def request_ticket(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db import workflow  # Register workflow tables used by prerequisite checks.
    from distr.core.kanban import project_execution
    from distr.core.work_intake.service import record_ticket_request

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    @contextlib.contextmanager
    def get_session():
        with factory() as db:
            yield db
    with get_session() as db:
        ticket = KanbanTicket(id=7, lane_id=1, title="Fix the UI")
        record_ticket_request(ticket, "Fix the UI", 11)
        db.add(ticket)
        db.commit()
    monkeypatch.setattr("distr.core.db.get_session", get_session)
    monkeypatch.setattr(project_execution, "get_session", get_session)
    monkeypatch.setattr("distr.core.planning.prerequisites.get_session", get_session)
    yield
    engine.dispose()


@pytest.mark.parametrize(
    ("origin", "cancelled", "model_override"),
    [("cli", False, None), ("proactive_orchestrator", False, None),
     ("cli", True, None), ("cli", False, "explicit-model")],
)
def test_run_project_task_records_backend_handoff(monkeypatch, origin, cancelled, model_override):
    from distr.core.project_cli_backends import registry

    selected_model = model_override or "available-default"
    probes = []

    def resolve_default(folder):
        probes.append(folder)
        return "available-default"

    monkeypatch.setattr(
        "distr.core.project_cli_backends.catalog_probe.codex_automatic_model_override",
        resolve_default,
    )

    class FakeBackend:
        id = "codex"
        name = "Codex"

        def setup_status(self):
            return SimpleNamespace(ready=True)

        async def send_task(self, task, on_event=None):
            assert task.model == selected_model
            assert getattr(task, "handoff_event_id", None) == 111
            assert task.instruction.startswith("Captured canonical criteria and flags\n")
            if on_event:
                on_event({"type": "message_end", "message": {"content": "done"}})
            return BackendTaskResult(True, "codex", "codex", output="Status: completed",
                                     evidence={"canonical_evidence": {"criteria": {}}})

    events = []
    completed = []
    handoffs = []
    sessions = []
    forwarded = []

    monkeypatch.setattr(registry, "get_backend", lambda backend_id: FakeBackend())
    monkeypatch.setattr("distr.core.kanban.canonical_launch.worker_contract_context",
                        lambda identity: "Captured canonical criteria and flags" if identity == 77 else "")
    monkeypatch.setattr(registry, "_git_status_short", lambda folder: [" M app.py"])
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.create_execution_session",
        lambda **kwargs: sessions.append(kwargs) or 77,
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.append_execution_event",
        lambda *args, **kwargs: False if cancelled and args[1] == "message_end" else events.append((args, kwargs)),
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.complete_execution_session",
        lambda *args, **kwargs: completed.append((args, kwargs)),
    )
    monkeypatch.setattr("distr.core.kanban.project_execution.execution_session_is_cancelled",
                        lambda session_id: cancelled and session_id == 77)

    def fake_record_backend_handoff(**kwargs):
        handoffs.append(kwargs)
        return 111 if kwargs.get("event_type", "backend_handoff_created") == "backend_handoff_created" else 112

    monkeypatch.setattr("distr.core.orchestrator.record_backend_handoff", fake_record_backend_handoff)
    monkeypatch.setattr("distr.core.terminal.get_project_runtime_snapshot", lambda project_id: {})

    result = asyncio.run(
        registry.run_project_task(
            SimpleNamespace(id=3, name="Demo", folder_location="/tmp/demo", coding_backend="codex", coding_backend_model="auto"),
            "Fix the UI with token=abc123456789012345678901234567890.",
            workflow_id=4,
            run_id=5,
            step_id=6,
            ticket_id=7,
            chat_id=8,
            backend_id_override="codex",
            model_override=model_override,
            board_id_override=9,
            origin=origin,
            on_event=forwarded.append,
            proactive_candidate_id=42,
            turn_id=11,
        )
    )

    assert probes == ([] if model_override else ["/tmp/demo"])
    assert sessions[0]["selected_model"] == selected_model
    assert sessions[0]["input_packet"]["model"] == selected_model
    assert ("unavailable CLI default" in sessions[0]["selection_reason"]) == (model_override is None)
    if cancelled:
        assert result.success is False and result.execution_session_id == 77
        assert not result.output
        assert len(handoffs) == 1 and not completed and not forwarded
        return
    assert result.success is True
    assert sessions[0]["input_packet"]["chat_id"] == 8
    assert sessions[0]["input_packet"]["turn_id"] == 11
    assert sessions[0]["input_packet"]["board_id"] == 9
    assert sessions[0]["input_packet"].get("proactive_candidate_id") == (
        42 if origin == "proactive_orchestrator" else None
    )
    assert len(handoffs) == 2
    created = handoffs[0]
    updated = handoffs[1]
    assert created["status"] == "dispatched"
    assert created["packet"]["backend_id"] == "codex"
    assert created["packet"]["execution_session_id"] == 77
    assert "abc123456789012345678901234567890" not in created["packet"]["instruction"]
    assert updated["event_type"] == "backend_handoff_updated"
    assert updated["status"] == "completed"
    assert completed
    packet = completed[-1][1]["output_packet"]
    assert packet["status"] == "completed"
    assert packet["canonical_evidence"] == {"criteria": {}}
    assert packet["artifacts"] == []
    assert packet["memory_delta"]["summary"] == "Status: completed"
    assert packet["diagnostics"] == {"backend_id": "codex", "engine": "codex"}
    assert packet["next_actions"] == {
        "recommended": ["Validate the worker result before closing the ticket."]
    }


def test_run_project_task_does_not_treat_same_backend_live_session_as_another_cli(monkeypatch):
    from distr.core.project_cli_backends import registry
    from distr.core.project_cli_backends.live_sessions import (
        clear_live_session_buffer,
        set_live_session_connected,
        set_live_session_running,
    )

    class FakeBackend:
        id = "codex"
        name = "Codex"

        def setup_status(self):
            return SimpleNamespace(ready=True)

        async def send_task(self, task, on_event=None):
            return BackendTaskResult(True, "codex", "codex", output="ok")

    events = []
    completed = []
    project = SimpleNamespace(
        id=42,
        name="Demo",
        folder_location="/tmp/demo",
        coding_backend="codex",
        coding_backend_model="auto",
    )

    clear_live_session_buffer(42, "codex", board_id=9)
    set_live_session_connected(42, "codex", True, board_id=9, external_session_id="thread-42")
    set_live_session_running(42, "codex", True, board_id=9)

    monkeypatch.setattr(registry, "get_backend", lambda backend_id: FakeBackend())
    monkeypatch.setattr(registry, "_git_status_short", lambda folder: [])
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.create_execution_session",
        lambda **kwargs: 88,
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.append_execution_event",
        lambda *args, **kwargs: events.append((args, kwargs)),
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.complete_execution_session",
        lambda *args, **kwargs: completed.append((args, kwargs)),
    )
    monkeypatch.setattr("distr.core.terminal.get_project_runtime_snapshot", lambda project_id: {})
    monkeypatch.setattr("distr.core.orchestrator.record_backend_handoff", lambda **kwargs: 222)

    try:
        result = asyncio.run(
            registry.run_project_task(
                project,
                "Explain the project",
                backend_id_override="codex",
                board_id_override=9,
            )
        )
    finally:
        set_live_session_running(42, "codex", False, board_id=9)
        set_live_session_connected(42, "codex", False, board_id=9, external_session_id="")
        clear_live_session_buffer(42, "codex", board_id=9)

    assert result.success is True
    assert result.error == ""
    assert result.execution_session_id == 88


def test_run_project_task_records_preflight_failure_before_dispatch(monkeypatch):
    from distr.core.project_cli_backends import registry

    class FakeBackend:
        id = "codex"
        name = "Codex"

        def setup_status(self):
            return SimpleNamespace(
                ready=False,
                message="Codex CLI authentication required.",
                setup_instructions="Run codex login.",
                to_dict=lambda: {
                    "id": "codex",
                    "ready": False,
                    "state": "auth_required",
                    "message": "Codex CLI authentication required.",
                },
            )

        async def send_task(self, task, on_event=None):
            raise AssertionError("preflight failure must not dispatch work")

    events = []
    completed = []

    monkeypatch.setattr(registry, "get_backend", lambda backend_id: FakeBackend())
    monkeypatch.setattr(registry, "_git_status_short", lambda folder: [])
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.create_execution_session",
        lambda **kwargs: 91,
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.append_execution_event",
        lambda *args, **kwargs: events.append((args, kwargs)),
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.complete_execution_session",
        lambda *args, **kwargs: completed.append((args, kwargs)),
    )
    monkeypatch.setattr("distr.core.terminal.get_project_runtime_snapshot", lambda project_id: {})

    result = asyncio.run(
        registry.run_project_task(
            SimpleNamespace(
                id=3,
                name="Demo",
                folder_location="/tmp/demo",
                coding_backend="codex",
                coding_backend_model="auto",
            ),
            "Fix the UI",
            workflow_id=4,
            run_id=5,
            step_id=6,
            ticket_id=7,
            backend_id_override="codex",
        )
    )

    assert result.success is False
    assert result.execution_session_id == 91
    assert "authentication required" in result.error
    assert events[0][0] == (91, "preflight")
    assert events[0][1]["status"] == "failed"
    assert events[0][1]["payload"]["backend_id"] == "codex"
    assert events[0][1]["payload"]["preflight"]["ready"] is False
    assert completed[0][0] == (91,)
    assert completed[0][1]["success"] is False
    packet = completed[0][1]["output_packet"]
    assert packet["status"] == "failed"
    assert packet["diagnostics"]["error"] == "Codex CLI authentication required."
    assert packet["memory_delta"]["blockers"] == ["Codex CLI authentication required."]
    assert packet["next_actions"] == {
        "recommended": ["Resolve the reported error, then retry the worker."]
    }


def test_run_project_task_closes_execution_session_when_cancelled(monkeypatch):
    from distr.core.project_cli_backends import registry

    class CancelledBackend:
        id = "codex"
        name = "Codex"

        def setup_status(self):
            return SimpleNamespace(ready=True)

        async def send_task(self, task, on_event=None):
            raise asyncio.CancelledError()

    completed = []
    monkeypatch.setattr(registry, "get_backend", lambda backend_id: CancelledBackend())
    monkeypatch.setattr(registry, "_git_status_short", lambda folder: [])
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.create_execution_session",
        lambda **kwargs: 98,
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.append_execution_event",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "distr.core.kanban.project_execution.complete_execution_session",
        lambda *args, **kwargs: completed.append((args, kwargs)),
    )
    monkeypatch.setattr("distr.core.terminal.get_project_runtime_snapshot", lambda project_id: {})
    monkeypatch.setattr("distr.core.orchestrator.record_backend_handoff", lambda **kwargs: 300)

    async def execute():
        return await registry.run_project_task(
            SimpleNamespace(
                id=3,
                name="Demo",
                folder_location="/tmp/demo",
                coding_backend="codex",
                coding_backend_model="auto",
            ),
            "Fix the UI",
            backend_id_override="codex",
        )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(execute())

    assert completed[-1][0] == (98,)
    assert completed[-1][1]["success"] is False
    assert completed[-1][1]["error"] == "Codex execution cancelled."
