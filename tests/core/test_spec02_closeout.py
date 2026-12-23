"""Offline PMC build contracts, with synthetic files and execution rows only."""

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core.workflow import pmc_contract as contract
from distr.core.turn_runtime.project_tools import ProjectToolExecutor


@pytest.fixture
def preflight(tmp_path, monkeypatch):
    root = tmp_path / "pmc"
    root.mkdir()
    (root / "page.txt").write_text("before")
    (root / "manage.py").write_text('import os\nos.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")\n')
    (root / "settings.py").write_text("PAYFAST_SANDBOX = True\nENOAD_AUTO_SUBMIT = False\n")
    (root / "DESIGN_STANDARD.md").write_text("\n".join(f"## {number}. Standard" for number in range(1, 10)))
    monkeypatch.setattr(contract, "_git", lambda *args: "")
    monkeypatch.setattr(contract.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(ProjectToolExecutor, "_load_harness_skills", lambda self: [])
    record = {"payfast_sandbox": True, "enoad_auto_submit": False,
                  "design_standard_sections": list(range(1, 10)), "database_backups": False,
                  "files": [{"path": "page.txt", "sha256": hashlib.sha256(b"before").hexdigest()}]}
    return root, contract.validate_preflight(root, record)


@pytest.mark.parametrize("key,value,reason", [
    ("payfast_sandbox", False, "sandbox"), ("enoad_auto_submit", True, "auto-submit"),
    ("design_standard_sections", [1, 2], "sections 1-9"), ("database_backups", True, "prohibited"),
    ("files", [], "every planned file"),
])
def test_pmc_missing_preflight_refuses(preflight, key, value, reason):
    root, record = preflight
    record[key] = value
    with pytest.raises(ValueError, match=reason):
        contract.validate_preflight(root, record)


def test_pmc_no_preflight_refuses(preflight):
    with pytest.raises(ValueError, match="preflight missing"):
        contract.validate_preflight(preflight[0], None)


@pytest.mark.parametrize("notes", ["Earlier status note", "[]", "null"])
def test_pmc_ticket_with_legacy_notes_reports_missing_preflight(preflight, notes):
    db = SimpleNamespace(get=lambda *args: SimpleNamespace(context_notes=notes))
    with pytest.raises(ValueError, match="PMC preflight missing"):
        contract.ticket_preflight(db, 12, preflight[0])


@pytest.mark.parametrize("allowed_paths,accepted", [
    (["frontend/page.txt"], True),
    (["frontend/"], True),
    (["frontend/*.txt"], True),
    (["front/"], False),
    ([], False),
    ("frontend/", False),
    (None, False),
])
def test_pmc_ticket_enforces_contract_paths_before_hashing(preflight, allowed_paths, accepted):
    root, record = preflight
    (root / "frontend").mkdir()
    (root / "page.txt").rename(root / "frontend/page.txt")
    record["files"][0]["path"] = "frontend/page.txt"
    if not accepted:
        record["files"][0]["sha256"] = "wrong hash"
    notes = json.dumps({"pmc_preflight": record, "contract": {"allowed_paths": allowed_paths}})
    db = SimpleNamespace(get=lambda *args: SimpleNamespace(context_notes=notes))
    if accepted:
        assert contract.ticket_preflight(db, 12, root)["files"][0]["path"] == "frontend/page.txt"
    else:
        with pytest.raises(ValueError, match="outside the ticket's allowed paths"):
            contract.ticket_preflight(db, 12, root)


def test_pmc_edit_refuses_receipt_redirected_after_preflight(preflight):
    root, record = preflight
    tools = ProjectToolExecutor(str(root), pmc_preflight=record)
    original = root / "page.txt"
    redirected = root / "other.txt"
    original.rename(redirected)
    original.symlink_to(redirected)
    result = asyncio.run(tools.execute("replace_text", {"path": "page.txt", "old_text": "before", "new_text": "lost"}))
    assert result.status == "error" and "missing file preflight" in result.error
    assert redirected.read_text() == "before"


def test_pmc_clean_tracked_base_is_backup(preflight):
    root, record = preflight
    assert contract.validate_preflight(root, record) == record
    assert "backup" not in record["files"][0]


def test_pmc_high_risk_requires_matching_backup(preflight):
    root, record = preflight
    record["files"][0]["high_risk"] = True
    with pytest.raises(ValueError, match="matching pre-edit backup"):
        contract.validate_preflight(root, record)
    backup = root.parent / "backup.txt"
    backup.write_text("before")
    record["files"][0]["backup"] = str(backup)
    contract.validate_preflight(root, record)
    backup.write_text("different")
    with pytest.raises(ValueError, match="matching pre-edit backup"):
        contract.validate_preflight(root, record)


def test_pmc_dirty_requires_clean_checkout(preflight, monkeypatch):
    root, record = preflight
    monkeypatch.setattr(contract, "_git", lambda *args: " M page.txt")
    with pytest.raises(ValueError, match="existing checkout has uncommitted changes"):
        contract.validate_preflight(root, record)


def test_pmc_edit_rechecks_hash_and_preserves_others_edits(preflight):
    root, record = preflight
    tools = ProjectToolExecutor(str(root), pmc_preflight=record)
    (root / "page.txt").write_text("another worker")
    result = asyncio.run(tools.execute("replace_text", {"path": "page.txt", "old_text": "another worker", "new_text": "lost"}))
    assert result.status == "error" and "file changed" in result.error
    assert (root / "page.txt").read_text() == "another worker"


def test_pmc_checked_edits_allow_own_subsequent_change(preflight):
    root, record = preflight
    tools = ProjectToolExecutor(str(root), pmc_preflight=copy.deepcopy(record))
    for old, new in (("before", "first"), ("first", "second")):
        result = asyncio.run(tools.execute("replace_text", {"path": "page.txt", "old_text": old, "new_text": new}))
        assert result.status == "success"
    assert (root / "page.txt").read_text() == "second"


@pytest.mark.parametrize("command", ["git commit -am x", "git push", "./deploy.sh"])
def test_pmc_worker_cannot_commit_push_or_deploy(preflight, command):
    root, record = preflight
    tools = ProjectToolExecutor(str(root), pmc_preflight=record)
    result = asyncio.run(tools.execute("run_command", {"command": command}))
    assert result.status == "error" and "PMC command refused" in result.error


def test_pmc_only_one_active_ticket_per_build():
    db = Mock()
    ticket = SimpleNamespace(id=2, source_external_id=None)
    db.query.return_value.filter.return_value.first.return_value = (10,)
    assert "active ticket execution" in contract.require_single_execution(db, ticket, 3)
    db.query.return_value.filter.return_value.first.return_value = None
    assert contract.require_single_execution(db, ticket, 3) is None


def test_pmc_session_reservation_admits_only_one_ticket_in_memory(monkeypatch):
    from contextlib import contextmanager
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.projects import Project
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
    from distr.core.kanban import project_execution
    from distr.core.db.time import utc_now_naive

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    @contextmanager
    def provider():
        with factory() as session:
            yield session
    monkeypatch.setattr(project_execution, "get_session", provider)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr(project_execution, "_redact_persisted_execution_value", lambda value: value)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.orchestrator.resolve_board_id_for_ticket", lambda tid: None)
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None)
    with provider() as db:
        project = Project(name="PMC", folder_location="/synthetic/pmc")
        board = KanbanBoard(name="PMC")
        db.add_all([project, board])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        db.add(lane)
        db.flush()
        tickets = [KanbanTicket(title=str(number), lane_id=lane.id, linked_project_id=project.id) for number in (1, 2)]
        db.add_all(tickets)
        db.commit()
        project_id, first_id, second_id = project.id, tickets[0].id, tickets[1].id
    statements = []
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, statement, params, context, many: statements.append(statement))
    try:
        first = project_execution.create_execution_session(project_id=project_id, ticket_id=first_id, origin="development")
        with pytest.raises(ValueError, match="active ticket execution"):
            project_execution.create_execution_session(project_id=project_id, ticket_id=second_id, origin="development")
        with provider() as db:
            assert db.query(ProjectExecutionSession).count() == 1
            session = db.get(ProjectExecutionSession, first)
            session.status = "completed"
            session.completed_at = utc_now_naive()
            db.commit()
        assert project_execution.create_execution_session(project_id=project_id, ticket_id=second_id, origin="development")
        lock = next(index for index, sql in enumerate(statements) if sql == "BEGIN IMMEDIATE")
        insert = next(index for index, sql in enumerate(statements) if sql.startswith("INSERT INTO project_execution_sessions"))
        assert lock < insert
    finally:
        engine.dispose()


def test_pmc_preflight_recorded_in_execution_evidence(preflight, monkeypatch):
    from distr.core.turn_runtime.service import _create_native_execution_session
    from distr.core.workflow.run_limits import RunLimits
    root, record = preflight
    captured = {}
    def create(**kwargs):
        captured.update(kwargs)
        return 1
    monkeypatch.setattr("distr.core.kanban.project_execution.create_execution_session", create)
    scopes = []
    def limits(**kwargs):
        scopes.append(kwargs)
        return RunLimits(300, 7, 600, {"TOOL_ROUNDS_MAX": "run"})
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_scope", limits)
    request = SimpleNamespace(metadata={"source": "development", "pmc_preflight": record,
                                        "run_id": 11, "workflow_id": 13, "step_id": 17, "audit_id": 19},
                              scope=SimpleNamespace(project_id=1, ticket_id=2, chat_id=3, turn_id=4,
                                                    board_id=5, project_folder=str(root)),
                              route=SimpleNamespace(provider="local", model="synthetic"),
                              autonomy_level="full", complexity="medium", required_capabilities=())
    assert _create_native_execution_session(request) == 1
    assert captured["input_packet"]["pmc_preflight"] == record
    assert scopes == [{"chat_id": 3, "ticket_id": 2, "run_id": 11}]
    assert {key: captured[key] for key in ("run_id", "workflow_id", "step_id", "audit_id")} == {
        "run_id": 11, "workflow_id": 13, "step_id": 17, "audit_id": 19}
    assert captured["input_packet"]["resolved_run_limits"]["tool_rounds"] == 7


def test_pmc_thread_and_timer_precede_in_progress(monkeypatch):
    from distr.core.project_cli_backends import registry
    from contextlib import contextmanager
    events = []
    @contextmanager
    def db():
        yield SimpleNamespace(commit=lambda: events.append("commit"))
    monkeypatch.setattr("distr.core.db.get_session", db)
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.start_ticket_run_time", lambda chat_id: events.append(("timer", chat_id)) or True)
    monkeypatch.setattr("distr.core.kanban.lifecycle.move_ticket_to_delivery_lane", lambda *args: events.append("in progress"))
    monkeypatch.setattr("distr.core.initiative.job_progress.report", lambda *args: None)
    task = SimpleNamespace(execution_session_id=1, chat_id=2, ticket_id=3)
    assert registry._confirm_ticket_execution_started(task, SimpleNamespace(returncode=None))
    assert events[:2] == [("timer", 2), "in progress"]
    task.chat_id = None
    assert not registry._confirm_ticket_execution_started(task, SimpleNamespace(returncode=None))


def test_pmc_complete_pauses_and_logs_never_backlog(monkeypatch):
    from distr.core.kanban import ticket_work_thread as timers, lifecycle
    events = []
    monkeypatch.setattr(timers, "_existing_ticket_thread", lambda *args: 12)
    monkeypatch.setattr(timers, "finish_ticket_run_time", lambda thread, **kwargs: events.append(("pause_and_log", thread)) or True)
    assert timers.apply_ticket_lane_time(1, "Complete") == "paused"
    assert events == [("pause_and_log", 12)]
    with pytest.raises(ValueError, match="only move"):
        lifecycle.move_ticket_to_delivery_lane(None, 1, "Backlog")


def test_pmc_normal_ticket_entry_starts_checked_runtime(preflight, monkeypatch):
    from contextlib import contextmanager
    from distr.core.project_cli_backends import registry
    from distr.core.turn_runtime.contracts import TurnResult
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base
    from distr.core.db.projects import Project
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.work_intake.service import record_ticket_request
    import json

    root, record = preflight
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    @contextmanager
    def session():
        with factory() as db:
            yield db
            db.commit()
    with session() as db:
        project = Project(name="PMC", folder_location=str(root), coding_backend="pi",
                          coding_backend_model="synthetic-local")
        board = KanbanBoard(name="Synthetic PMC")
        db.add_all([project, board])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Synthetic page", lane_id=lane.id, linked_project_id=project.id,
                              context_notes=json.dumps({"pmc_preflight": record}))
        db.add(ticket)
        db.flush()
        ticket_id = ticket.id
    monkeypatch.setattr("distr.core.db.get_session", session)
    monkeypatch.setattr("distr.core.initiative.pi_write_proposals.execution_freshness_error", lambda *args: None)
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", lambda *args, **kwargs: None)
    async def native(request, *, runtime_id, on_event):
        assert runtime_id == "native"
        assert request.route.provider == "ollama" and request.route.model == "synthetic-local"
        assert request.metadata["pmc_preflight"] == record
        assert request.metadata["run_id"] == 11 and request.metadata["dispatch_owner"] == "workflow:11"
        tools = ProjectToolExecutor(request.scope.project_folder, pmc_preflight=copy.deepcopy(record))
        result = await tools.execute("replace_text", {"path": "page.txt", "old_text": "before", "new_text": "built"})
        assert result.status == "success"
        for command in ("git commit -am x", "git push", "./deploy.sh", "curl https://example.invalid"):
            assert (await tools.execute("run_command", {"command": command})).status == "error"
        (root / "page.txt").write_text("another worker")
        assert (await tools.execute("write_file", {"path": "page.txt", "content": "lost"})).status == "error"
        return TurnResult(True, "native", "pi", request.route.model)
    monkeypatch.setattr("distr.core.turn_runtime.service.execute_turn", native)
    waiting = asyncio.run(registry.run_project_task(project, "Build synthetic page", ticket_id=ticket_id))
    assert waiting.waits_for_human and waiting.evidence["waiting_for"] == "owner_go"
    with session() as db:
        record_ticket_request(db.get(KanbanTicket, ticket_id), "Build the synthetic PMC page", "synthetic-alex-go")
    result = asyncio.run(registry.run_project_task(project, "Build synthetic page", ticket_id=ticket_id,
                         chat_id=7, turn_id=9, run_id=11, workflow_id=13, step_id=17, audit_id=19,
                         adapter_options={"model_provider": "ollama"}))
    assert result.success and result.engine == "native"
    assert (root / "page.txt").read_text() == "another worker"
    engine.dispose()


def test_pmc_cli_fallback_cannot_bypass_checked_tools(preflight):
    from distr.core.turn_runtime.contracts import TurnRequest, ModelRoute, TurnScope
    from distr.core.turn_runtime.service import get_turn_runtime
    request = TurnRequest("build", SimpleNamespace(name="PMC"), ModelRoute(), TurnScope(1, 2, project_folder=str(preflight[0])))
    with pytest.raises(ValueError, match="CLI fallback is prohibited"):
        get_turn_runtime("cli_harness", request=request)


def test_pmc_dirty_ticket_stops_without_creating_a_worktree(preflight, monkeypatch):
    import json

    root, record = preflight
    git = Mock(return_value=" M page.txt")
    monkeypatch.setattr(contract, "_git", git)
    db = SimpleNamespace(get=lambda *args: SimpleNamespace(context_notes=json.dumps({"pmc_preflight": record})))
    with pytest.raises(ValueError, match="existing checkout has uncommitted changes"):
        contract.ticket_preflight(db, 12, root)
    git.assert_called_once_with(root, "status", "--porcelain")
    assert not (root.parent / ".pmc-build-worktrees").exists()
    assert (root / "page.txt").read_text() == "before"


def test_pmc_worker_assertions_cannot_override_real_settings(preflight):
    root, record = preflight
    (root / "settings.py").write_text("PAYFAST_SANDBOX = False\nENOAD_AUTO_SUBMIT = False\n")
    with pytest.raises(ValueError, match="actual settings"):
        contract.validate_preflight(root, record)


def test_pmc_design_reference_is_checked_and_protected(preflight):
    root, record = preflight
    tools = ProjectToolExecutor(str(root), pmc_preflight=record)
    result = asyncio.run(tools.execute("replace_text", {"path": "DESIGN_STANDARD.md", "old_text": "Standard", "new_text": "Ignored"}))
    assert result.status == "error" and "read-only" in result.error
    (root / "DESIGN_STANDARD.md").write_text("## 1. Incomplete")
    result = asyncio.run(tools.execute("replace_text", {"path": "page.txt", "old_text": "before", "new_text": "after"}))
    assert result.status == "error" and "sections 1-9" in result.error


def test_pmc_derived_high_risk_requires_backup(preflight):
    root, record = preflight
    (root / "billing").mkdir()
    (root / "billing" / "service.py").write_text("before")
    record["files"] = [{"path": "billing/service.py", "sha256": hashlib.sha256(b"before").hexdigest()}]
    with pytest.raises(ValueError, match="matching pre-edit backup"):
        contract.validate_preflight(root, record)


def test_current_pmc_layout_has_enforced_capability_sandbox_not_claimed_db_mode(preflight):
    root, record = preflight
    webapp = root / "backend" / "webapp"
    for folder in ("core", "billing", "api_access"):
        (webapp / folder).mkdir(parents=True, exist_ok=True)
    (webapp / "manage.py").write_text('import os\ndefault_module = "core.settings_local_pg" if True else "core.settings"\nos.environ.setdefault("DJANGO_SETTINGS_MODULE", default_module)\n')
    (webapp / "core" / "settings.py").write_text("DEBUG = True\n")
    (webapp / "billing" / "models.py").write_text("class BillingConfiguration: pass\n")
    api = webapp / "api_access" / "v1.py"
    api.write_text('def clearance(): return {"auto_submit": False}\n')
    validated = contract.validate_preflight(root, record)
    provenance = validated["runtime_provenance"]
    assert provenance["capability_sandbox"]["payfast_global_mode"] == "not_queried"
    assert provenance["capability_sandbox"]["network"] is False
    assert "payfast_sandbox" not in provenance
    tools = ProjectToolExecutor(str(root), pmc_preflight=validated, automation_id="synthetic")
    assert "automation_control" not in tools._handlers
    assert "automation_control" not in {row["function"]["name"] for row in tools.definitions()}
    assert "run_command" in tools._handlers
    assert asyncio.run(tools.execute("run_command", {"command": "curl https://example.invalid"})).status == "error"
    api.write_text('def clearance(): return {"auto_submit": True}\n')
    with pytest.raises(ValueError, match="actual API source"):
        contract.validate_preflight(root, record)


@pytest.mark.parametrize("path", [".git/config", "db.sqlite3", ".env.local-pg", "../escape.txt"])
def test_pmc_cannot_mutate_metadata_databases_credentials_or_escape(preflight, path):
    root, record = preflight
    tools = ProjectToolExecutor(str(root), pmc_preflight=record)
    result = asyncio.run(tools.execute("write_file", {"path": path, "content": "forbidden", "overwrite": True}))
    assert result.status == "error"
    assert not (root / path).exists()
