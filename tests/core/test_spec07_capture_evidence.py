"""Capture/process provenance with synthetic images, mocked commands, no browser or screen access."""
import asyncio
import contextlib
import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base
from distr.core.db.projects import Project
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession, ProjectExecutionEvent
from distr.core.kanban import capture_evidence as producer
from distr.core.turn_runtime.project_tools import ProjectToolExecutor


@pytest.fixture
def capture(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    @contextlib.contextmanager
    def session():
        with factory() as db:
            yield db
            db.commit()
    root = tmp_path / "repo"
    root.mkdir()
    evidence = tmp_path / "evidence"
    monkeypatch.setattr(producer, "get_session", session)
    monkeypatch.setattr(producer, "ticket_evidence_dir", lambda *args: evidence)
    contract = {"environments": ["dev"]}
    monkeypatch.setattr(producer, "read_canonical_launch", lambda *args: {"execution_root": str(root), "contract": contract})
    commit = ["a" * 40]
    status = [""]
    monkeypatch.setattr(producer.subprocess, "run", lambda argv, **kwargs: SimpleNamespace(
        stdout=status[0] if "status" in argv else commit[0] + "\n"))
    with session() as db:
        project, board = Project(name="Synthetic", folder_location=str(root)), KanbanBoard(name="Synthetic")
        db.add_all([project, board])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Synthetic capture", lane_id=lane.id, linked_project_id=project.id)
        db.add(ticket)
        db.flush()
        execution = ProjectExecutionSession(project_id=project.id, ticket_id=ticket.id, status="running")
        db.add(execution)
        db.flush()
        execution_id = execution.id
    image = tmp_path / "synthetic.png"
    from PIL import Image
    Image.new("RGB", (1, 1), "white").save(image)
    now = datetime.now(timezone.utc)
    before, after = (now - timedelta(seconds=2)).isoformat(), (now - timedelta(seconds=1)).isoformat()
    result = subprocess.CompletedProcess([], 0, "synthetic verified output", "")
    def completed(exit_code=0):
        result.returncode = exit_code
        return producer.record_process_completion(execution_id, root=root, command="npm run build", result=result,
                                                  started_at_utc=before, completed_at_utc=after,
                                                  started_commit=producer.process_start_commit(execution_id, root))
    yield SimpleNamespace(root=root, evidence=evidence, session=session, execution_id=execution_id,
                          image=image, completed=completed, commit=commit, status=status, contract=contract,
                          now=now.isoformat(), result=result)
    engine.dispose()


def test_actual_process_event_and_image_capture_bind_bytes_scope_and_order(capture):
    process_id = capture.completed()
    receipt = producer.record_capture(capture.execution_id, capture.image, source="browser_bridge", captured_at_utc=capture.now)
    assert receipt["process_event_id"] == process_id
    assert receipt["commit"] == "a" * 40 and receipt["environment"] == "dev"
    assert receipt["width"] == receipt["height"] == 1
    assert receipt["image"]["sha256"] == hashlib.sha256(capture.image.read_bytes()).hexdigest()
    assert (capture.evidence / receipt["image"]["file"]).read_bytes() == capture.image.read_bytes()
    with capture.session() as db:
        process = db.get(ProjectExecutionEvent, process_id)
        payload = json.loads(process.payload)
        assert process.event_type == "verification_process_completed"
        assert payload["exit_code"] == 0 and payload["command"] == "npm run build"
        assert payload["clean_candidate_before"] is payload["clean_candidate_after"] is True
        assert (capture.evidence / payload["output"]["file"]).read_text() == "synthetic verified output"
        event = db.get(ProjectExecutionEvent, receipt["capture_event_id"])
        assert event.event_type == "visual_capture_completed" and event.session_id == capture.execution_id


@pytest.mark.parametrize("problem", ["missing", "failed", "different_commit", "early", "ambiguous_environment"])
def test_capture_cannot_invent_a_successful_preceding_build(capture, problem):
    if problem != "missing":
        capture.completed(exit_code=1 if problem == "failed" else 0)
    if problem == "different_commit":
        capture.commit[0] = "b" * 40
    if problem == "ambiguous_environment":
        capture.contract["environments"] = ["dev", "staging"]
    stamp = "2000-01-01T00:00:00+00:00" if problem == "early" else capture.now
    with pytest.raises(ValueError):
        producer.record_capture(capture.execution_id, capture.image, source="browser_bridge", captured_at_utc=stamp)
    with capture.session() as db:
        assert db.query(ProjectExecutionEvent).filter_by(event_type="visual_capture_completed").count() == 0


def test_native_guarded_command_completion_records_real_result_without_running_it(capture, monkeypatch):
    monkeypatch.setattr(ProjectToolExecutor, "_load_harness_skills", lambda *args: [])
    execute = Mock(return_value=capture.result)
    monkeypatch.setattr("distr.core.rtk_support.run_cancellable_shell_command", execute)
    tools = ProjectToolExecutor(str(capture.root))
    tools.execution_session_id = capture.execution_id
    result = asyncio.run(tools.execute("run_command", {"command": "npm run build"}))
    assert result.status == "success"
    execute.assert_called_once()
    with capture.session() as db:
        event = db.query(ProjectExecutionEvent).filter_by(event_type="verification_process_completed").one()
        assert json.loads(event.payload)["stdout_sha256"] == hashlib.sha256(capture.result.stdout.encode()).hexdigest()


def test_browser_snapshot_existing_boundary_attaches_actual_capture_receipt(capture, monkeypatch):
    from distr.core import browser_bridge
    capture.completed()
    emit = Mock(return_value=91)
    monkeypatch.setattr(browser_bridge, "emit_orchestration_event", emit)
    session = browser_bridge.BrowserArtifactSession("synthetic", str(capture.root), execution_session_id=capture.execution_id)
    assert browser_bridge.record_browser_snapshot(session, screenshot_path=str(capture.image)) == 91
    receipt = emit.call_args.kwargs["payload"]["validation_capture"]
    with capture.session() as db:
        assert db.get(ProjectExecutionEvent, receipt["capture_event_id"]).session_id == capture.execution_id


def test_process_output_is_shared_redacted_and_does_not_store_raw_secret(capture):
    capture.result.stdout = "password=synthetic-fixture-value\nBuild verified."
    identity = capture.completed()
    with capture.session() as db:
        output = json.loads(db.get(ProjectExecutionEvent, identity).payload)["output"]
    assert "synthetic-fixture-value" not in (capture.evidence / output["file"]).read_text()


@pytest.mark.parametrize("environment", ["production-local", "live-dev", "not-really-dev", "dev-production", "development"])
def test_environment_cannot_be_inferred_from_a_misleading_name(capture, environment):
    capture.contract["environments"] = [environment]
    with pytest.raises(ValueError):
        capture.completed()


def test_explicit_trusted_environment_kind_supports_a_named_environment(capture):
    capture.contract.update(environments=["synthetic-preview"], environment_kinds={"synthetic-preview": "staging"})
    capture.completed()
    result = producer.record_capture(capture.execution_id, capture.image, source="browser_bridge", captured_at_utc=capture.now)
    assert result["environment_kind"] == "staging" and result["environment"] == "synthetic-preview"


def test_candidate_change_during_command_cannot_be_recorded_as_verified(capture):
    with pytest.raises(ValueError, match="HEAD changed"):
        producer.record_process_completion(capture.execution_id, root=capture.root, command="npm run build", result=capture.result,
                                          started_at_utc=capture.now, completed_at_utc=capture.now, started_commit="b" * 40)


@pytest.mark.parametrize("stage", ["before", "after", "capture"])
def test_dirty_working_tree_cannot_launder_unchanged_head_as_committed_proof(capture, stage):
    capture.status[0] = " M page.txt" if stage == "before" else ""
    started = producer.process_start_commit(capture.execution_id, capture.root)
    capture.status[0] = " M page.txt" if stage == "after" else ""
    identity = producer.record_process_completion(
        capture.execution_id, root=capture.root, command="npm run build", result=capture.result,
        started_at_utc=capture.now, completed_at_utc=capture.now, started_commit=started)
    with capture.session() as db:
        payload = json.loads(db.get(ProjectExecutionEvent, identity).payload)
        assert payload["clean_candidate_before"] is (stage != "before")
        assert payload["clean_candidate_after"] is (stage != "after")
    capture.status[0] = " M page.txt" if stage == "capture" else ""
    with pytest.raises(ValueError):
        producer.record_capture(capture.execution_id, capture.image, source="browser_bridge", captured_at_utc=capture.now)
