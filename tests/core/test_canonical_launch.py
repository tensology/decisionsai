import contextlib
import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
from distr.core.db.projects import Project
from distr.core.kanban import canonical_launch as capture, project_execution


@pytest.fixture
def launch(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def provider():
        with factory() as db:
            yield db

    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path / "evidence"))
    monkeypatch.setattr(project_execution, "get_session", provider)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    monkeypatch.setattr(project_execution, "publish_direct_stop", lambda report: None)
    monkeypatch.setattr(project_execution, "_start_thread_timer", lambda *args: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    monkeypatch.setattr("distr.core.orchestrator.resolve_board_id_for_ticket", lambda *args: None)
    monkeypatch.setattr("distr.gui.web.workflow_events.increment_workflow_updated", lambda: None)
    folder = tmp_path / "repo"
    folder.mkdir()
    (folder / "dirty.py").write_text("original dirty content\n")
    (folder / "new.py").write_text("untracked content\n")
    commands = []
    git_overrides = {}

    def read_only_git(command, **kwargs):
        commands.append(command)
        operation = command[4:]
        outputs = {
            ("rev-parse", "HEAD"): b"a" * 40 + b"\n",
            ("rev-parse", "--abbrev-ref", "HEAD"): b"main\n",
            ("status", "--porcelain=v1", "-z", "--untracked-files=all"): b" M dirty.py\0?? new.py\0",
            ("diff", "HEAD", "--binary", "--no-ext-diff"): b"synthetic dirty diff\n",
            ("diff", "HEAD", "--name-only", "-z", "--no-ext-diff", "--no-renames"): b"dirty.py\0",
            ("diff", "--cached", "HEAD", "--binary", "--no-ext-diff"): b"",
            ("diff", "--cached", "HEAD", "--name-only", "-z", "--no-ext-diff", "--no-renames"): b"",
            ("ls-files", "--others", "--exclude-standard", "-z"): b"new.py\0",
            ("diff", "--binary", "--no-ext-diff", "a" * 40, "a" * 40, "--"): b"",
        }
        key = tuple(operation)
        stdout = git_overrides[key] if key in git_overrides else outputs[key]
        return SimpleNamespace(stdout=stdout.decode() if kwargs.get("text") else stdout)

    monkeypatch.setattr(capture.subprocess, "run", read_only_git)
    contract = {"defect": True, "visual": True, "high_risk": False, "read_only": False,
                "scope": "widget", "constraints": "local only", "environments": ["dev"], "land_on": [],
                "criteria": {"1": {"observable": "widget displays", "command": "check widget"}},
                "allowed_paths": ["widget.py"]}
    with provider() as db:
        project = Project(name="Synthetic", folder_location=str(folder))
        board = KanbanBoard(name="Synthetic")
        root = Chat(title="Source")
        db.add_all([project, board, root])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        turn = Chat(parent_id=root.id, input="Fix the widget.\nKeep ABC-123 verbatim.")
        db.add_all([lane, turn])
        db.flush()
        ticket = KanbanTicket(title="Widget", lane_id=lane.id, linked_project_id=project.id,
            source_chat_id=root.id, context_notes=json.dumps({"contract": contract, "source_request": {
                "source_request_quote": turn.input, "source_turn_id": turn.id,
            }}))
        db.add(ticket)
        db.commit()
        values = SimpleNamespace(provider=provider, project_id=project.id, ticket_id=ticket.id,
                                 turn_id=turn.id, board_id=board.id, folder=folder, commands=commands,
                                 git_overrides=git_overrides)
    yield values
    engine.dispose()


def start(launch, **inputs):
    return project_execution.create_execution_session(project_id=launch.project_id,
        ticket_id=launch.ticket_id, origin="development", input_packet=inputs)


def test_session_boundary_captures_persisted_source_contract_and_scope(launch):
    session_id = start(launch, contract={"defect": False}, source={"quote": "forged"},
                       canonical_launch={"file": "forged", "sha256": "bad"})
    with launch.provider() as db:
        captured = capture.read_canonical_launch(db, session_id)
    assert captured["contract"]["defect"] is True
    assert captured["source"]["turn_id"] == launch.turn_id
    assert captured["literals"] == ["Fix the widget.", "Keep ABC-123 verbatim."]
    assert captured["baseline"]["file_hashes"] == {
        name: hashlib.sha256((launch.folder / name).read_bytes()).hexdigest()
        for name in ("dirty.py", "new.py")
    }
    assert captured["baseline"]["index_diff_sha256"] == hashlib.sha256(b"").hexdigest()
    assert set(captured["baseline"]["file_modes"]) == {"dirty.py", "new.py"}
    assert all(command[1] == "--no-optional-locks"
               and command[4] in {"rev-parse", "status", "diff", "ls-files"}
               for command in launch.commands)


@pytest.mark.parametrize("flag,value", [("defect", False), ("visual", False), ("high_risk", False), ("read_only", True)])
def test_rerun_cannot_weaken_recorded_flags(launch, flag, value):
    if flag == "high_risk":
        with launch.provider() as db:
            ticket = db.get(KanbanTicket, launch.ticket_id)
            notes = json.loads(ticket.context_notes)
            notes["contract"][flag] = True
            ticket.context_notes = json.dumps(notes)
            db.commit()
    first = start(launch)
    with launch.provider() as db:
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["contract"][flag] = value
        ticket.context_notes = json.dumps(notes)
        db.commit()
    with pytest.raises(ValueError, match="cannot weaken|cannot reclassify"):
        start(launch)
    with launch.provider() as db:
        assert db.query(ProjectExecutionSession).count() == 1
        assert capture.read_canonical_launch(db, first)["source"]["turn_id"] == launch.turn_id


def test_rerun_retains_original_request_and_can_raise_risk(launch):
    first = start(launch)
    with launch.provider() as db:
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["contract"]["high_risk"] = True
        notes["source_request"] = {"source_request_quote": "replaced", "source_turn_id": 999999}
        ticket.context_notes = json.dumps(notes)
        db.commit()
    with pytest.raises(ValueError, match="existing validation packet belongs to an active execution"):
        start(launch)
    project_execution.complete_execution_session(first, success=False, error="Synthetic first stop")
    second = start(launch)
    with launch.provider() as db:
        before, after = (capture.read_canonical_launch(db, sid) for sid in (first, second))
    assert after["source"] == before["source"]
    assert after["contract"]["high_risk"] is True
    assert after["previous_launch"]


@pytest.mark.parametrize("notes", ["{}", "legacy free text", "[]", '{"contract":{"read_only":true}}'])
def test_worker_input_cannot_opt_in_without_persisted_contract(launch, notes):
    with launch.provider() as db:
        ticket = db.get(KanbanTicket, launch.ticket_id)
        ticket.context_notes = notes
        db.commit()
    session_id = start(launch, canonical_launch={"file": "forged"}, contract={"defect": True})
    with launch.provider() as db:
        assert "canonical_launch" not in json.loads(db.get(ProjectExecutionSession, session_id).input_packet)


def test_complete_canonical_shape_rejects_malformed_flag_values(launch):
    with launch.provider() as db:
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["contract"]["defect"] = "false"
        ticket.context_notes = json.dumps(notes)
        db.commit()
    with pytest.raises(ValueError, match="explicit contract applicability flags"):
        start(launch)


def test_changed_launch_artifact_blocks_rerun(launch):
    first = start(launch)
    with launch.provider() as db:
        reference = json.loads(db.get(ProjectExecutionSession, first).input_packet)["canonical_launch"]
    (capture.ticket_evidence_dir(launch.ticket_id) / reference["file"]).write_text("{}")
    with pytest.raises(ValueError, match="unreachable or has changed"):
        start(launch)


def test_ui_request_source_is_captured_from_persisted_ticket(launch):
    with launch.provider() as db:
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["source_request"] = {"origin": "ui", "source_turn_id": "ui:fixture:2026-01-01T00:00:00Z",
                                   "source_request_quote": "Create the widget from the ticket editor."}
        ticket.context_notes = json.dumps(notes)
        db.commit()
    session_id = start(launch)
    with launch.provider() as db:
        recorded = capture.read_canonical_launch(db, session_id)
    record = json.loads(capture._artifact(capture.ticket_evidence_dir(launch.ticket_id),
                                         recorded["source"]["turn_record"]).read_bytes())
    assert record["type"] == "ticket_request"
    assert record["input"] == "Create the widget from the ticket editor."
    assert recorded["literals"] == [record["input"]]


def test_truncated_quote_cannot_drop_original_request_constraints(launch):
    with launch.provider() as db:
        turn = db.get(Chat, launch.turn_id)
        turn.input = "Build widget.\nNever deploy."
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["source_request"]["source_request_quote"] = "Build widget."
        ticket.context_notes = json.dumps(notes)
        db.commit()
    with pytest.raises(ValueError, match="does not match the persisted user turn"):
        start(launch)
    with launch.provider() as db:
        assert db.query(ProjectExecutionSession).count() == 0


def test_launch_cannot_capture_ticket_under_another_project(launch):
    with launch.provider() as db:
        project = Project(name="Other synthetic project", folder_location=str(launch.folder))
        db.add(project)
        db.commit()
        other_id = project.id
    with pytest.raises(ValueError, match="belongs to another project"):
        project_execution.create_execution_session(project_id=other_id, ticket_id=launch.ticket_id,
                                                   origin="development")


def test_source_redaction_retains_original_digest_without_false_byte_claim(launch):
    text = "api_key=" + "synthetic-credential-for-redaction"
    with launch.provider() as db:
        turn = db.get(Chat, launch.turn_id)
        turn.input = text
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["source_request"]["source_request_quote"] = text
        ticket.context_notes = json.dumps(notes)
        db.commit()
    session_id = start(launch)
    with launch.provider() as db:
        source = capture.read_canonical_launch(db, session_id)["source"]
    assert source["redacted"] is True
    assert source["original_quote_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert source["quote"]["sha256"] != source["original_quote_sha256"]


def test_dirty_pmc_launch_captures_validated_execution_and_original_source_separately(launch, monkeypatch):
    from distr.core.workflow import pmc_contract

    isolated = launch.folder.parent / "isolated-worktree"
    isolated.mkdir()
    (isolated / "dirty.py").write_text("tracked base content\n")
    (isolated / "new.py").write_text("isolated new content\n")
    original = (launch.folder / "dirty.py").read_bytes()
    validated = []
    common = str(launch.folder / ".git")
    monkeypatch.setattr(pmc_contract, "_git", lambda root, *args: common)
    monkeypatch.setattr(pmc_contract, "validate_preflight", lambda root, record: validated.append(root))
    with launch.provider() as db:
        db.get(Project, launch.project_id).name = "PMC synthetic build"
        db.commit()
    preflight = {"worktree_root": str(isolated)}
    session_id = start(launch, project_folder=str(isolated), pmc_preflight=preflight)
    with launch.provider() as db:
        manifest = capture.read_canonical_launch(db, session_id)
    assert validated == [isolated]
    assert manifest["execution_root"] == str(isolated)
    assert manifest["source_root"] == str(launch.folder)
    assert manifest["baseline"]["file_hashes"]["dirty.py"] == hashlib.sha256(
        (isolated / "dirty.py").read_bytes()).hexdigest()
    assert manifest["source_baseline"]["file_hashes"]["dirty.py"] == hashlib.sha256(original).hexdigest()
    assert (launch.folder / "dirty.py").read_bytes() == original


def test_pmc_launch_does_not_accept_a_foreign_worktree(launch, monkeypatch):
    from distr.core.workflow import pmc_contract

    foreign = launch.folder.parent / "foreign"
    foreign.mkdir()
    monkeypatch.setattr(pmc_contract, "_git", lambda root, *args: str(root / ".git"))
    with launch.provider() as db:
        db.get(Project, launch.project_id).name = "PMC synthetic build"
        db.commit()
    with pytest.raises(ValueError, match="must belong to the client repository"):
        start(launch, project_folder=str(foreign), pmc_preflight={"worktree_root": str(foreign)})
