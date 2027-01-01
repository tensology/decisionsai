"""Offline stencil-to-build contract: synthetic source, SQLite, no worker or sends."""
import asyncio
import copy
import hashlib
import json
import socket
import subprocess
from pathlib import Path
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.orm import sessionmaker

from distr.core import db as database
from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketFile, ProjectExecutionSession
from distr.core.db.projects import Project
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import DevelopmentTimeEntry, DevelopmentWorkItem, PlanItem, PlanWorkspace
from distr.core.planning import blueprint, build, iface_shots, plan_tools, service, validation
from distr.core.workflow import pmc_contract


@pytest.fixture
def synthetic_plan(tmp_path, monkeypatch):
    from distr.core import chat
    from distr.core.kanban import project_execution
    from distr.core.workflow import development_control, development_threads
    from distr.core.turn_runtime.project_tools import ProjectToolExecutor
    from scripts import enforce_3_revert_test

    def forbidden(*args, **kwargs):
        pytest.fail("Synthetic flow must not start a worker, child process, network call or send")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    validator = validation._ValidatorWorker()
    monkeypatch.setattr(validation, "_WORKER", validator)
    popen = subprocess.Popen
    def parser_only(argv, *args, **kwargs):
        if (isinstance(argv, list) and len(argv) == 3 and Path(argv[0]).name == "node"
                and not kwargs.get("shell") and not kwargs.get("executable")
                and (argv[1], Path(argv[2])) in {
                    ("--max-old-space-size=128", Path(blueprint.__file__).with_name("validate_wireframe.mjs")),
                    ("--max-old-space-size=256", Path(validation.__file__).with_name("validator_worker.mjs")),
                }):
            return popen(argv, *args, **kwargs)
        return forbidden()
    monkeypatch.setattr(subprocess, "Popen", parser_only)
    monkeypatch.setattr(enforce_3_revert_test, "isolated_run", forbidden)
    monkeypatch.setattr("distr.core.project_cli_backends.run_project_task", forbidden)
    monkeypatch.setattr("distr.core.initiative.job_progress.report", lambda *a, **k: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **k: None)
    monkeypatch.setattr("distr.core.orchestrator.resolve_board_id_for_ticket", lambda tid: None)
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None)
    monkeypatch.setattr("distr.core.kanban.ticket_chat_notify.queue_source_chat_ticket_notice", lambda *a, **k: None)
    monkeypatch.setattr(ProjectToolExecutor, "_load_harness_skills", lambda self: {})
    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)

    root = tmp_path / "synthetic-pmc"
    root.mkdir()
    for name, content in {
        "base.html": "<main>{page}</main>", "home.html": "Home stencil", "about.html": "About stencil",
        "manage.py": 'import os\nos.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")\n',
        "settings.py": "PAYFAST_SANDBOX = True\nENOAD_AUTO_SUBMIT = False\n",
        "DESIGN_STANDARD.md": "\n".join(f"## {n}. Synthetic standard" for n in range(1, 10)),
    }.items():
        (root / name).write_text(content)
    monkeypatch.setattr(pmc_contract, "_git", lambda *a: "")
    # Pretend synthetic files are tracked; no git process or repository is needed.
    def tracked(argv, **kwargs):
        assert argv[:3] == ["git", "-C", str(root)] and argv[3] == "ls-files"
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(pmc_contract, "subprocess", SimpleNamespace(run=tracked))

    engine = create_engine(f"sqlite:///{tmp_path / 'synthetic.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)

    @contextmanager
    def session():
        with factory() as db:
            yield db

    for module in (database, chat, service, build, project_execution, development_control, development_threads):
        monkeypatch.setattr(module, "get_session", session)
    monkeypatch.setattr(project_execution, "engine", engine)
    monkeypatch.setattr(build, "_global_complexity_route", lambda level: {
        "backend": "pi", "model": "synthetic-local", "model_provider": "ollama"})
    monkeypatch.setattr(service, "_workspace_sitemap", lambda db, row, *, read_only=False: {"coverage": "verified", "nodes": [
        {"id": "about", "route": "/about", "template": "about.html"},
        {"id": "home", "route": "/", "template": "home.html"}], "edges": []})
    monkeypatch.setattr(iface_shots, "interface_shot_status", lambda wid: {"shots": {}, "saved": []})
    wire = '\n'.join(
        f'screen "{label}" route={route}\n  section "{label} content"\n'
        '  input "Search" type=text\n  button "Find"'
        for label, route in (("About", "/about"), ("Home", "/")))
    with session() as db:
        db.add(Project(id=1, name="Synthetic PMC", folder_location=str(root)))
        db.add(KanbanBoard(id=1, name="Synthetic board", default_project_id=1))
        db.add_all([KanbanLane(id=1, board_id=1, name="Backlog"),
                    KanbanLane(id=2, board_id=1, name="In Progress"),
                    KanbanLane(id=3, board_id=1, name="QA"),
                    KanbanLane(id=4, board_id=1, name="Complete")])
        db.add(PlanWorkspace(id=1, board_key="decisions:1", project_id=1))
        db.add(PlanItem(id=1, workspace_id=1, item_type="wireframe", title="Stencil", content_format="wire", content=wire))
        db.add(PlanItem(id=2, workspace_id=1, item_type="document", title="Base template and planning notes",
                        content_format="markdown", content="Use the shared navigation, type and colours. Build Home before About."))
        db.commit()
    try:
        yield SimpleNamespace(root=root, session=session, engine=engine, execution=project_execution)
    finally:
        validator.shutdown()
        engine.dispose()


def test_native_runtime_preserves_verified_preflight_at_launch(synthetic_plan, monkeypatch):
    from distr.core.turn_runtime.contracts import ModelRoute, TurnRequest, TurnScope
    from distr.core.turn_runtime.service import get_turn_runtime

    site = synthetic_plan
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    monkeypatch.setattr("distr.core.turn_runtime.model_registry.create_native_model_adapter", lambda **_: object())
    original = hashlib.sha256((site.root / "home.html").read_bytes()).hexdigest()
    preflight = {
        "payfast_sandbox": True, "enoad_auto_submit": False, "database_backups": False,
        "design_standard_sections": list(range(1, 10)),
        "files": [{"path": "home.html", "sha256": original}],
    }
    request = TurnRequest(
        instruction="Build the synthetic home page.",
        project=SimpleNamespace(name="Synthetic PMC"),
        route=ModelRoute(provider="ollama", model="synthetic-local"),
        scope=TurnScope(chat_id=1, project_id=1, project_folder=str(site.root)),
        metadata={"pmc_preflight": preflight},
    )
    runtime = get_turn_runtime("native", request=request)
    recorded = request.metadata["pmc_preflight"]
    assert recorded["runtime_provenance"] == pmc_contract.runtime_provenance(site.root)
    assert "runtime_provenance" not in preflight
    result = asyncio.run(runtime._tools.execute(
        "write_file", {"path": "home.html", "content": "Built home", "overwrite": True},
    ))
    assert result.status == "success"
    assert recorded["files"][0]["sha256"] == original


def test_legacy_blueprint_waits_for_owner_complete_on_pilot_cards(synthetic_plan):
    site = synthetic_plan
    with site.session() as db:
        base = KanbanTicket(lane_id=3, linked_project_id=1, title="Base",
                            source_external_id="pmc-blueprint:base-template", workflow_status="completed")
        about = KanbanTicket(lane_id=1, linked_project_id=1, title="About",
                             source_external_id="pmc-blueprint:about")
        features = KanbanTicket(lane_id=1, linked_project_id=1, title="Features",
                                source_external_id="pmc-blueprint:features")
        home = KanbanTicket(lane_id=1, linked_project_id=1, title="Home",
                            source_external_id="pmc-blueprint:home")
        program = KanbanTicket(lane_id=3, linked_project_id=1, title="Blueprint program",
                               source_external_id="pmc-blueprint-program")
        unrelated = KanbanTicket(lane_id=1, linked_project_id=1, title="Ordinary work")
        db.add_all([base, about, features, home, program, unrelated])
        db.commit()

        assert pmc_contract.require_single_execution(db, base, 1) is None
        assert pmc_contract.require_single_execution(db, unrelated, 1) is None
        assert f"#{base.id}" in (pmc_contract.require_single_execution(db, about, 1) or "")
        assert pmc_contract.require_single_execution(db, about, 1, local_verification=True) is None
        with pytest.raises(ValueError, match="accepted Complete"):
            site.execution.create_execution_session(project_id=1, ticket_id=about.id)

        base.lane_id = 4
        db.flush()
        assert pmc_contract.require_single_execution(db, about, 1) is None
        assert pmc_contract.require_single_execution(db, features, 1) is None
        about.lane_id = 4
        features.lane_id = 3
        db.flush()
        assert f"#{features.id}" in (pmc_contract.require_single_execution(db, home, 1) or "")
        features.lane_id = 4
        db.commit()
        assert "build pilot report" in (pmc_contract.require_single_execution(db, home, 1) or "")
        with pytest.raises(ValueError, match="build pilot report"):
            site.execution.create_execution_session(project_id=1, ticket_id=home.id)
        assert pmc_contract.require_single_execution(db, home, 1, local_verification=True) is None

        path = site.root / "Build pilot report.md"
        report_file = KanbanTicketFile(ticket_id=program.id, filename=path.name, file_path=str(path))
        db.add(report_file)
        db.flush()
        report = {"attachment_id": report_file.id, "pilot_ticket_ids": [base.id, about.id]}
        program.context_notes = json.dumps({"build_pilot_report": report})
        path.write_text("Synthetic report for the completed pilot.")
        assert "build pilot report" in (pmc_contract.require_single_execution(db, home, 1) or "")

        report["pilot_ticket_ids"].append(features.id)
        program.context_notes = json.dumps({"build_pilot_report": report})
        report_file.ticket_id = home.id
        assert "build pilot report" in (pmc_contract.require_single_execution(db, home, 1) or "")
        report_file.ticket_id = program.id
        path.unlink()
        assert "build pilot report" in (pmc_contract.require_single_execution(db, home, 1) or "")
        path.write_text("Synthetic report for the completed pilot.")
        assert pmc_contract.require_single_execution(db, home, 1) is None
        assert db.query(ProjectExecutionSession).count() == 0


def test_pmc_stencil_to_reserved_build_and_complete(synthetic_plan):
    from distr.core.kanban import lifecycle, ticket_work_thread
    from distr.core.project_cli_backends import registry
    from distr.core.turn_runtime.project_tools import ProjectToolExecutor

    site = synthetic_plan
    output = plan_tools.plan_blueprint(project_folder=str(site.root))
    assert output["ok"] and {p["route"] for p in output["pages"]} == {"/", "/about"}
    for page in output["pages"]:
        assert page["fields"] == [{"name": "Search", "type": "text"}]
        assert page["sections"] and page["buttons"] == ["Find"]
        draft = plan_tools.plan_page_ticket(page["route"], project_folder=str(site.root))
        assert draft["ok"] and draft["ready"] and draft["route"] == page["route"]
        assert all(text in draft["description"] for text in (f"Route: `{page['route']}`", "## Stencil", "Search", "Find", "## Acceptance"))

    tasks = blueprint.workspace_task_graph(1, page_dependencies={"/about": ["/"]})
    assert [t["key"] for t in tasks] == ["base-template", "page:/", "page:/about"]
    assert [t["depends_on"] for t in tasks] == [[], ["base-template"], ["base-template", "page:/"]]
    assert all(t["acceptance_criteria"] and "shared navigation" in t["description"] for t in tasks)
    built = plan_tools.plan_build_tickets(tasks, project_folder=str(site.root))
    assert built["ok"] and built["result"]["created"] == 3
    rows = built["result"]["tasks"]
    ids = [row["id"] for row in rows]
    assert [row["depends_on"] for row in rows] == [[], [ids[0]], ids[:2]]
    assert plan_tools.plan_build_tickets(tasks, project_folder=str(site.root))["result"]["reused"] == 3
    with site.session() as db:
        for task, tid in zip(tasks, ids):
            ticket = db.get(KanbanTicket, tid)
            assert ticket.lane_id == 1 and ticket.linked_project_id == 1
            assert json.loads(ticket.context_notes)["plan_build"]["task"]["description"] == task["description"]
            assert not ticket.send_to_cli and ticket.workflow_status is None
        assert db.query(ProjectExecutionSession).count() == 0
        assert db.query(DevelopmentWorkItem).count() == 0
        with pytest.raises(ValueError, match="preflight missing"):
            pmc_contract.ticket_preflight(db, ids[0], site.root)

    record = {"payfast_sandbox": True, "enoad_auto_submit": False, "database_backups": False,
              "design_standard_sections": list(range(1, 10)), "files": [{"path": "home.html",
              "sha256": hashlib.sha256((site.root / "home.html").read_bytes()).hexdigest()}]}
    invalid = {**copy.deepcopy(record), "database_backups": True}
    with pytest.raises(ValueError, match="database backups are prohibited"):
        pmc_contract.validate_preflight(site.root, invalid)
    observations = []
    canary = "fixture-only-withheld-value"
    (site.root / ".env").write_text("API_KEY=" + canary)
    for tid, filename in zip(ids, ("base.html", "home.html", "about.html")):
        record["files"] = [{"path": filename, "sha256": hashlib.sha256((site.root / filename).read_bytes()).hexdigest()}]
        if filename == "base.html":
            backup = site.root.parent / "synthetic-base.backup"
            backup.write_bytes((site.root / filename).read_bytes())
            record["files"][0]["backup"] = str(backup)
        with site.session() as db:
            ticket = db.get(KanbanTicket, tid)
            notes = json.loads(ticket.context_notes)
            notes["pmc_preflight"] = record
            ticket.context_notes = json.dumps(notes)
            db.commit()
            checked = pmc_contract.ticket_preflight(db, tid, site.root)
        tools = ProjectToolExecutor(str(site.root), pmc_preflight=checked)
        for command in ("git commit -am synthetic", "git push", "./deploy.sh", "python manage.py loaddata fixture.json",
                        "python manage.py dumpdata", "pg_dump synthetic", "pg_dumpall", "mysqldump synthetic",
                        "sqlite3 synthetic.db .dump"):
            refused = asyncio.run(tools.execute("run_command", {"command": command}))
            assert refused.status == "error" and "PMC command refused" in refused.error
            observations.append(refused)
        secret_read = asyncio.run(tools.execute("read_file", {"path": ".env"}))
        assert secret_read.status == "error" and secret_read.error == "tainted_secret_path_blocked"
        assert secret_read.output is None
        observations.append(secret_read)
        for path in ("db.sqlite3", ".env", "../production.html"):
            assert asyncio.run(tools.execute("write_file", {"path": path, "content": "refused"})).status == "error"
        assert not (site.root / "db.sqlite3").exists()

        reservation = site.execution.create_execution_session(project_id=1, ticket_id=tid, origin="development")
        other = next(other for other in ids if other != tid)
        with pytest.raises(ValueError, match="active ticket execution"):
            site.execution.create_execution_session(project_id=1, ticket_id=other, origin="development")
        thread = ticket_work_thread.ensure_ticket_work_thread(tid)
        assert thread and ticket_work_thread.ensure_ticket_work_thread(tid) == thread
        task = SimpleNamespace(ticket_id=tid, chat_id=None, execution_session_id=reservation)
        assert not registry._confirm_ticket_execution_started(task, SimpleNamespace(returncode=None))
        task.chat_id = thread

        moves = []
        def before_move(mapper, connection, ticket):
            if ticket.id != tid or not inspect(ticket).attrs.lane_id.history.has_changes():
                return
            item = connection.execute(select(DevelopmentWorkItem.__table__).where(DevelopmentWorkItem.chat_id == thread)).mappings().one()
            assert item["time_started_at"] is not None and item["time_paused"] is False
            assert connection.execute(select(Chat.id).where(Chat.id == thread)).scalar_one() == thread
            moves.append(ticket.lane_id)
        event.listen(KanbanTicket, "before_update", before_move)
        try:
            assert registry._confirm_ticket_execution_started(task, SimpleNamespace(returncode=None))
            assert moves == [2]
        finally:
            event.remove(KanbanTicket, "before_update", before_move)
        with site.session() as db:
            assert db.get(KanbanTicket, tid).lane_id == 2
            execution = db.get(ProjectExecutionSession, reservation)
            execution.status, execution.completed_at = "completed", utc_now_naive()
            item = db.query(DevelopmentWorkItem).filter_by(chat_id=thread).one()
            item.time_started_at = utc_now_naive() - timedelta(seconds=65)
            # Simulate the human Complete move; automation cannot accept its own work.
            db.get(KanbanTicket, tid).lane_id = 4
            db.commit()
        assert ticket_work_thread.apply_ticket_lane_time(tid, "Complete") == "paused"
        assert ticket_work_thread.apply_ticket_lane_time(tid, "Complete") == "unchanged"
        with site.session() as db:
            item = db.query(DevelopmentWorkItem).filter_by(chat_id=thread).one()
            entry = db.query(DevelopmentTimeEntry).filter_by(chat_id=thread).one()
            assert item.time_paused and item.time_started_at is None
            assert entry.seconds >= 65 and entry.source == "auto_pause"
            assert entry.work_item_id == item.id and entry.ended_at >= entry.started_at
            with pytest.raises(ValueError, match="only move"):
                lifecycle.move_ticket_to_delivery_lane(db, tid, "Backlog")
            assert db.get(KanbanTicket, tid).lane_id == 4

    # Synthetic output contains page labels, never client records or credentials.
    serialized = json.dumps([output, tasks, built, [vars(row) for row in observations]]).lower()
    assert not any(marker in serialized for marker in (canary, "passport", "date_of_birth", "password=", "api_key=", "bearer "))


@pytest.mark.parametrize("dependencies", [{"/about": ["/missing"]}, {"/missing": []}, {"/": ["/about"], "/about": ["/"]}, {"/": ["/"]}, {"/about": "/"}])
def test_invalid_page_dependencies_create_no_tickets(synthetic_plan, dependencies):
    with pytest.raises(ValueError):
        blueprint.workspace_task_graph(1, page_dependencies=dependencies)
    with synthetic_plan.session() as db:
        assert db.query(KanbanTicket).count() == 0


def test_missing_stencil_creates_no_tickets(synthetic_plan):
    with synthetic_plan.session() as db:
        db.get(PlanItem, 1).content = 'screen "Home" route=/'
        db.commit()
    with pytest.raises(ValueError, match="needs a stencil"):
        blueprint.workspace_task_graph(1)
    with synthetic_plan.session() as db:
        assert db.query(KanbanTicket).count() == 0
