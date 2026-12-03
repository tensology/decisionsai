import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
import pytest

from distr.core.db import Chat
from distr.core.db.kanban import KanbanTicket, ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, DevelopmentWorkItem
from distr.core.kanban import canonical_packet, project_execution, validation
from tests.core.test_canonical_launch import launch, start


@pytest.mark.parametrize(("route_type", "origin", "via_workflow", "launch_request"), [
    ("native_turn", "development", False, "turn"),
    ("native_turn", "development", True, "turn"),
    ("project_cli", "development", True, "turn"),
    ("project_cli", "kanban_ticket", True, "turn"),
    ("project_cli", "kanban_ticket", True, "board"),
    ("project_cli", "kanban_ticket", True, "unmarked"),
])
def test_runtime_builds_truthful_launch_packet_and_incomplete_stop(
    launch, monkeypatch, route_type, origin, via_workflow, launch_request,
):
    from distr.core.workflow import development_control, development_harness
    from distr.core.kanban import lane_history
    from distr.core.work_intake.service import ticket_execution_precondition_error

    clock = [datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=1)]
    for module in (project_execution, canonical_packet, development_control, lane_history):
        monkeypatch.setattr(module, "utc_now_naive", lambda: clock[0])
    monkeypatch.setattr(development_control, "get_session", launch.provider)
    monkeypatch.setattr(development_harness, "development_execution_active", lambda chat_id: via_workflow)
    monkeypatch.setattr(development_harness, "development_execution_state",
                        lambda chat_id: {"id": run_id, "direct": False, "status": "running"})
    monkeypatch.setattr(project_execution, "_record_ticket_outcome", lambda session_id: None)
    monkeypatch.setattr(project_execution, "publish_direct_stop", lambda report: None)
    early_timers = []
    monkeypatch.setattr(project_execution, "_start_thread_timer", early_timers.append)
    with launch.provider() as db:
        turn = db.get(Chat, launch.turn_id)
        chat_id = turn.parent_id
        turn.input = f"Start ticket #{launch.ticket_id}"
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes.pop("source_request")
        ticket.context_notes = json.dumps(notes)
        item = DevelopmentWorkItem(chat_id=chat_id, identity_key="canonical:synthetic",
            local_ticket_id=launch.ticket_id, project_id=launch.project_id,
            time_paused=True, time_accumulated_seconds=0)
        db.add(item)
        workflow_id = run_id = None
        if via_workflow:
            workflow = AutoWorkflow(name="Synthetic workflow")
            db.add(workflow)
            db.flush()
            workflow_id = workflow.id
            run = AutoWorkflowRun(workflow_id=workflow_id, chat_id=chat_id, ticket_id=ticket.id,
                                  board_id=launch.board_id, status="running", run_data=json.dumps({
                                      "project_id": launch.project_id, "ticket_dispatch": True,
                                      "board_user_request": launch_request == "board",
                                  }))
            db.add(run)
            db.flush()
            run_id = run.id
        db.commit()
        assert ticket_execution_precondition_error(db, launch.ticket_id,
            chat_id=chat_id, turn_id=launch.turn_id) is None
        db.commit()
    session_id = project_execution.create_execution_session(
        project_id=launch.project_id, ticket_id=launch.ticket_id, origin=origin,
        route_type=route_type, workflow_id=workflow_id, run_id=run_id,
        input_packet={"chat_id": chat_id, "board_id": launch.board_id,
                      **({"turn_id": launch.turn_id} if launch_request == "turn" else {})},
    )
    path = validation.ticket_evidence_dir(launch.ticket_id) / "validation.json"
    initial = json.loads(path.read_bytes())
    assert early_timers == []
    assert initial["run_status"] == "queued"
    assert "timer_delta_seconds" not in initial["launch"]
    assert initial["contract"]["request_literals"] == [f"Start ticket #{launch.ticket_id}"]
    assert validation._receipt(path.parent, initial["contract"]["literal_check"], "literals")["quote_in_transcript"] is True

    worker_event = "native_worker_started" if route_type == "native_turn" else "turn.started"
    project_execution.append_execution_event(session_id, worker_event, status="running")
    clock[0] += timedelta(seconds=4)
    project_execution.append_execution_event(session_id, "tool_result", status="running")
    clock[0] += timedelta(seconds=6)
    project_execution.complete_execution_session(session_id, success=False, error="Synthetic stop before verification")

    packet = json.loads(path.read_bytes())
    runtime = json.loads(validation._artifact(path.parent, packet["launch"]["runtime"]).read_bytes())
    assert packet["run_status"] == "failed"
    assert packet["launch"]["timer_delta_seconds"] == 4
    assert packet["launch"]["single_dispatch"] is True
    assert runtime["observed_start"]["timer_seconds"] == [0, 4]
    assert runtime["timer_entries"][0]["seconds"] == 10
    validation._check_source_turn(path.parent, packet)
    with monkeypatch.context() as patch:
        patch.setattr("distr.core.db.get_session", launch.provider)
        if launch_request == "unmarked":
            with pytest.raises(ValueError, match="no matching human board dispatch"):
                validation._check_launch(path.parent, packet)
        else:
            validation._check_launch(path.parent, packet)
        validation._check_trusted_launch(path.parent, packet)
        if launch_request == "board":
            with launch.provider() as db:
                db.add(ProjectExecutionSession(project_id=launch.project_id, ticket_id=launch.ticket_id,
                                               run_id=run_id, route_type=route_type, route_backend="pi",
                                               origin=origin, status="cancelled"))
                db.commit()
            with pytest.raises(ValueError, match="more than one execution session"):
                validation._check_launch(path.parent, packet)
    assert packet["source"] == initial["source"]
    assert packet["proof"]["status_before"]
    assert packet["proof"]["diff"]
    assert validation._artifact(path.parent, packet["proof"]["working_diff"]).read_bytes()
    assert any("authorized owner landing" in reason for reason in packet["blockers"])
    assert "revert_check" not in packet["proof"]
    assert "after_reproduction" not in packet["proof"]
    assert any("revert-test" in reason for reason in packet["blockers"])
    claims = json.loads(validation._artifact(path.parent, packet["report"]["inputs"]["claims"]).read_bytes())
    assert claims["status"] == "INCOMPLETE"
    assert all(not item["live"] and item["state"] == "not-done" for item in claims["items"])
    if via_workflow:
        with launch.provider() as db:
            item = db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one()
            assert item.time_paused
            expected_run_status = "failed" if origin == "kanban_ticket" else "running"
            assert db.get(AutoWorkflowRun, run_id).status == expected_run_status
            db.add(AutoWorkflowRun(workflow_id=workflow_id, chat_id=chat_id, status="running"))
            db.commit()
        development_control.resume_thread_time(chat_id)
        assert not development_control.settle_finished_thread_time(chat_id, finished_worker_run_id=run_id)
        with launch.provider() as db:
            assert not db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).one().time_paused


def test_existing_packet_is_never_replaced_or_adopted(launch):
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    directory.mkdir(parents=True)
    path = directory / "validation.json"
    original = b'{"historical_or_human_owned":"preserve exact bytes"}'
    path.write_bytes(original)
    with pytest.raises(ValueError, match="existing validation packet has no authenticated execution owner"):
        start(launch, canonical_packet={"file": "validation.json", "session_id": 1,
                                        "sha256": hashlib.sha256(original).hexdigest()})
    assert path.read_bytes() == original
    assert list(directory.iterdir()) == [path]
    with launch.provider() as db:
        assert not db.query(ProjectExecutionSession).count()


def test_human_legacy_recovery_versions_exact_old_packet_on_next_launch(launch, monkeypatch):
    import platform
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(platform, "processor", platform.machine)
    from distr.gui.web.routes import dev_approvals, kanban

    directory = validation.ticket_evidence_dir(launch.ticket_id)
    directory.mkdir(parents=True)
    path = directory / "validation.json"
    with launch.provider() as db:
        prior = ProjectExecutionSession(ticket_id=launch.ticket_id, project_id=launch.project_id,
                                        status="blocked", completed_at=datetime.now(timezone.utc), input_packet="{}")
        db.add(prior)
        db.flush()
        raw = json.dumps({"ticket_id": launch.ticket_id, "project_id": launch.project_id,
                          "board_id": launch.board_id, "launch": {"session_id": prior.id}}).encode()
        digest = hashlib.sha256(raw).hexdigest()
        root_id = db.get(Chat, launch.turn_id).parent_id
        approval = Chat(parent_id=root_id,
                        input=f"Preserve validation {digest} and prepare a fresh run for ticket #{launch.ticket_id}")
        db.add(approval)
        db.flush()
        approval_id = approval.id
        db.commit()
    path.write_bytes(raw)
    app = FastAPI()
    monkeypatch.setattr(kanban, "get_session", launch.provider)
    monkeypatch.setattr(dev_approvals, "_require_token", lambda request: None)
    app.include_router(kanban.create_routes(), prefix="/api")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        validation_url = f"/api/tickets/tickets/{launch.ticket_id}/validation"
        url = f"{validation_url}/prepare-fresh-run"
        click = {"origin": "http://127.0.0.1:8765", "sec-fetch-site": "same-origin", "sec-fetch-mode": "cors",
                 dev_approvals.USER_ACTION_HEADER: "click", "X-Decisions-Actor": "user"}
        approved = {"turn_id": approval_id, "packet_sha256": digest}
        recovery = client.get(validation_url).json()["validation"]["legacy_recovery"]
        assert recovery["turn_id"] == approval_id and not recovery["prepared"]
        assert client.post(url, json=approved).status_code == 403
        assert client.post(url, json={**approved, "packet_sha256": "older"}, headers=click).status_code == 409
        assert client.post(url, json={**approved, "turn_id": launch.turn_id}, headers=click).status_code == 409
        for _ in range(2):
            response = client.post(url, json=approved, headers=click)
            assert response.status_code == 200, response.text
        assert client.get(validation_url).json()["validation"]["legacy_recovery"]["prepared"]
        assert path.read_bytes() == raw
    path.write_bytes(raw + b" ")
    with pytest.raises(validation.CanonicalPacketConflict, match="no authenticated execution owner"):
        start(launch)
    path.write_bytes(raw)
    session_id = start(launch, chat_id=root_id, turn_id=approval_id, board_id=launch.board_id)
    packet = json.loads(path.read_bytes())
    assert packet["launch"]["session_id"] == session_id and packet["run_status"] == "queued"
    assert validation._artifact(directory, packet["previous_packet"]).read_bytes() == raw
    decision = validation._read_json(validation._artifact(directory, packet["previous_packet_recovery"]))
    assert decision["turn_id"] == approval_id and decision["packet_sha256"] == digest


@pytest.mark.parametrize(("drift", "expected"), [
    (None, None),
    ("index", "The Git index changed"),
    ("dirty_file", "Pre-existing dirty files changed"),
    ("dirty_mode", "Pre-existing dirty files changed"),
    ("path", "outside the authorized scope"),
])
def test_local_candidate_records_untracked_bytes_only_when_scope_is_preserved(launch, monkeypatch, drift, expected):
    session_id = start(launch)
    candidate_path = launch.folder / ("other.py" if drift == "path" else "widget.py")
    candidate_path.write_text("synthetic local candidate\n")
    launch.git_overrides[("ls-files", "--others", "--exclude-standard", "-z")] = (
        b"new.py\0" + candidate_path.name.encode() + b"\0"
    )
    if drift == "index":
        launch.git_overrides[("diff", "--cached", "HEAD", "--binary", "--no-ext-diff")] = b"staged"
    if drift == "dirty_file":
        (launch.folder / "dirty.py").write_text("changed pre-existing content")
    if drift == "dirty_mode":
        (launch.folder / "dirty.py").chmod(0o700)

    project_execution.complete_execution_session(session_id, success=False, error="Local evidence fixture")
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    packet = json.loads((directory / "validation.json").read_bytes())
    if expected:
        assert "working_candidate" not in packet["proof"]
        assert any(expected in reason for reason in packet["blockers"])
    else:
        candidate_artifact = validation._artifact(directory, packet["proof"]["working_candidate"])
        candidate = json.loads(candidate_artifact.read_bytes())
        assert candidate["session_id"] == session_id
        assert candidate["head_commit"] == packet["base_commit"] == packet["head_commit"]
        assert candidate["working_diff"] == packet["proof"]["working_diff"]
        assert candidate["status_after"] == packet["proof"]["status_after"]
        assert candidate["files"] == {
            "widget.py": {"sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest(),
                          "mode": candidate_path.stat().st_mode},
        }
        monkeypatch.setattr("distr.core.db.get_session", launch.provider)
        with pytest.raises(validation.EvidenceMissing, match="matches its recorded evidence"):
            validation._g2(directory, packet)
        independent = json.loads(json.dumps(packet))
        independent.setdefault("checker", {}).update(session_id="mechanical-123", runs={"G1": {"file": "receipt.json"}})
        with pytest.raises(validation.EvidenceMissing, match="matches its recorded evidence"):
            validation._g2(directory, independent)
        independent["proof"]["working_diff"] = {"file": "unrelated.diff", "sha256": "invalid"}
        with pytest.raises(ValueError, match="belongs to a different packet"):
            validation._g2(directory, independent)
        candidate_path.write_text("different bytes, same untracked path\n")
        with pytest.raises(ValueError, match="candidate path, contents or mode changed"):
            validation._g2(directory, packet)
        candidate_artifact.write_text("{}")
        with pytest.raises(validation.EvidenceMissing, match="unreachable or has changed"):
            validation._g2(directory, packet)
    assert any("distinct candidate commit" in reason for reason in packet["blockers"])


def test_qa_move_replays_authenticated_local_candidate_and_keeps_g2_blocked(launch, monkeypatch):
    from distr.core.kanban import closeout
    from distr.core.mempalace.selfimprove import review_gates

    worker_id = start(launch)
    (launch.folder / "widget.py").write_text("synthetic local candidate\n")
    launch.git_overrides[("ls-files", "--others", "--exclude-standard", "-z")] = b"new.py\0widget.py\0"
    project_execution.complete_execution_session(worker_id, success=True)
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    original = (directory / "validation.json").read_bytes()
    packet = json.loads(original)
    manifest = validation._read_json(validation._artifact(directory, packet["proof"]["working_candidate"]))

    monkeypatch.setattr("distr.core.db.get_session", launch.provider)
    monkeypatch.setattr(closeout, "get_session", launch.provider)
    for name in ("_check_trusted_launch", "_check_source_turn", "_check_launch", "_g1"):
        monkeypatch.setattr(validation, name, lambda *_args: None)
    monkeypatch.setattr(review_gates, "_script", lambda *_args, **_kwargs: "pass")
    invocations = []

    def run(repo, commit, command, _root, _temp, _deadline, environment, kind, *, working_files):
        invocations.append((repo, commit, command, environment, kind, working_files))
        return {"command": command, "result": "pass", "exit_code": 0,
                "completed_at_utc": "2026-12-03T10:00:00+00:00"}

    monkeypatch.setattr(review_gates, "_run_archived", run)
    readiness = validation.inspect_ticket_validation(launch.ticket_id, board_id=launch.board_id,
                                                     project_id=launch.project_id)
    assert readiness["stopped_at"] == "G2" and readiness["local_candidate_replay"] is True
    with pytest.raises(validation.ValidationBlocked, match="independent local criteria returned pass"):
        validation.require_validation_lane(launch.ticket_id, "QA", previous_lane="In Progress",
                                           board_id=launch.board_id, project_id=launch.project_id)
    assert invocations == [(str(launch.folder.resolve()), packet["base_commit"], "check widget",
                            "dev", "dev", manifest["files"])]
    with launch.provider() as db:
        evidence = db.query(ProjectExecutionSession).filter_by(route_type="validation_mechanical").one()
        assert evidence.status == "blocked"
        receipt = json.loads(evidence.output_packet)
        assert receipt["gates"] == {"G1": "pass", "G2": "blocked"}
        assert receipt["criteria"]["1"]["candidate_manifest_sha256"] == packet["proof"]["working_candidate"]["sha256"]
        assert receipt["criteria"]["1"]["result"] == "pass"
    assert (directory / "validation.json").read_bytes() == original


def test_human_packet_edit_blocks_later_targeted_runtime_updates(launch):
    session_id = start(launch)
    path = validation.ticket_evidence_dir(launch.ticket_id) / "validation.json"
    packet = json.loads(path.read_bytes())
    packet["contract"]["constraints"] = "Human amendment, preserve this exact content"
    changed = json.dumps(packet).encode()
    path.write_bytes(changed)
    project_execution.append_execution_event(session_id, "tool_result", status="running")
    assert path.read_bytes() == changed
    with launch.provider() as db:
        owner = json.loads(db.get(ProjectExecutionSession, session_id).input_packet)["canonical_packet"]
    assert "preserving" in owner["update_blocked"]


def test_failed_run_can_version_its_untouched_packet_for_a_new_go(launch):
    first = start(launch)
    project_execution.complete_execution_session(first, success=False, error="Synthetic first stop")
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    path = directory / "validation.json"
    original = path.read_bytes()
    with launch.provider() as db:
        # Independent checker executions occur after a worker and are not the
        # owner of its mutable runtime packet.
        db.add(ProjectExecutionSession(ticket_id=launch.ticket_id, project_id=launch.project_id,
            route_type="validation_mechanical", route_backend="script", origin="canonical_closeout",
            status="completed", input_packet="{}", completed_at=datetime.now(timezone.utc)))
        root_id = db.get(Chat, launch.turn_id).parent_id
        go = Chat(parent_id=root_id, input=f"Start ticket #{launch.ticket_id} again")
        db.add(go)
        db.commit()
        go_id = go.id
    second = start(launch, chat_id=root_id, turn_id=go_id, board_id=launch.board_id)
    packet = json.loads(path.read_bytes())
    assert packet["launch"]["session_id"] == second != first
    assert packet["run_status"] == "queued"
    assert packet["runtime_observations"] == []
    assert validation._artifact(directory, packet["previous_packet"]).read_bytes() == original
    assert packet["source"] == json.loads(original)["source"]


def test_new_run_preserves_a_human_amended_prior_packet(launch):
    first = start(launch)
    project_execution.complete_execution_session(first, success=False, error="Synthetic stop")
    path = validation.ticket_evidence_dir(launch.ticket_id) / "validation.json"
    packet = json.loads(path.read_bytes())
    packet["human_amendment"] = "Do not replace this reviewed packet"
    amended = json.dumps(packet).encode()
    path.write_bytes(amended)
    with pytest.raises(ValueError, match="existing validation packet differs from its recorded execution"):
        start(launch)
    assert path.read_bytes() == amended
    with launch.provider() as db:
        assert db.query(ProjectExecutionSession).count() == 1


@pytest.mark.parametrize("matching_candidate", [True, False])
def test_report_progress_uses_exact_criterion_receipts_not_worker_success(launch, monkeypatch, matching_candidate):
    monkeypatch.setattr(project_execution, "_record_ticket_outcome", lambda session_id: None)
    session_id = start(launch)
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    output = canonical_packet._artifact(directory, "observed-criterion-output", b"synthetic command output")
    stamp = datetime.now(timezone.utc).isoformat()
    with launch.provider() as db:
        process = ProjectExecutionEvent(session_id=session_id, event_type="verification_process_completed", status="completed",
            payload=json.dumps({"source": "project_tool", "command": "check widget", "exit_code": 0,
                "commit": "a" * 40 if matching_candidate else "b" * 40, "completed_at_utc": stamp, "output": output}))
        db.add(process)
        db.commit()
        process_id = process.id
    receipt = canonical_packet._artifact(directory, "criterion-result", {
        "check": "criterion", "criterion_id": "1", "result": "pass", "exit_code": 0,
        "head_commit": "a" * 40 if matching_candidate else "b" * 40,
        "command": "check widget", "timestamp_utc": stamp, "output": output, "process_event_id": process_id,
    })
    project_execution.complete_execution_session(session_id, success=True, output_packet={
        "canonical_evidence": {"criteria": {"1": receipt}},
    })
    packet = json.loads((directory / "validation.json").read_bytes())
    claims = json.loads(validation._artifact(directory, packet["report"]["inputs"]["claims"]).read_bytes())
    assert claims["items"][0]["state"] == ("done" if matching_candidate else "not-done")
    assert ("1" in claims["criteria"]) is matching_candidate
    # Passing one real check cannot claim a landed or independently accepted implementation.
    assert claims["status"] == "INCOMPLETE"
    assert claims["items"][0]["live"] is False
    assert any("authorized owner landing" in reason for reason in packet["blockers"])


def test_actual_capture_and_process_events_populate_packet_without_worker_attestations(launch, monkeypatch, tmp_path):
    from PIL import Image
    from distr.core.kanban import capture_evidence

    monkeypatch.setattr(capture_evidence, "get_session", launch.provider)
    monkeypatch.setattr(project_execution, "_record_ticket_outcome", lambda session_id: None)
    session_id = start(launch)
    project_execution.append_execution_event(session_id, "native_worker_started", status="running")
    original_git = capture_evidence.subprocess.run
    def clean_capture_candidate(command, **kwargs):
        # This producer fixture verifies a clean candidate; dirty capture refusal has separate coverage.
        if command[4:] == ["status", "--porcelain", "--untracked-files=all"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        return original_git(command, **kwargs)
    monkeypatch.setattr(capture_evidence.subprocess, "run", clean_capture_candidate)
    now = datetime.now(timezone.utc)
    process_id = capture_evidence.record_process_completion(session_id, root=launch.folder,
        command="check widget", result=subprocess.CompletedProcess([], 0, "widget verified", ""),
        started_commit=capture_evidence.process_start_commit(session_id, launch.folder),
        started_at_utc=(now - timedelta(seconds=2)).isoformat(),
        completed_at_utc=(now - timedelta(seconds=1)).isoformat())
    image = tmp_path / "observed-synthetic.png"
    Image.new("RGB", (1, 1), "white").save(image)
    observed = capture_evidence.record_capture(session_id, image, source="browser_bridge", captured_at_utc=now.isoformat())
    project_execution.complete_execution_session(session_id, success=True)
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    packet = json.loads((directory / "validation.json").read_bytes())
    capture = packet["proof"]["captures"][0]
    assert capture["capture_event_id"] == observed["capture_event_id"]
    assert capture["process_event_id"] == process_id
    assert capture["image"]["sha256"] == hashlib.sha256(image.read_bytes()).hexdigest()
    claims = json.loads(validation._artifact(directory, packet["report"]["inputs"]["claims"]).read_bytes())
    criterion = json.loads(validation._artifact(directory, claims["criteria"]["1"]).read_bytes())
    assert criterion["process_event_id"] == process_id
    assert claims["items"][0]["state"] == "done"
    assert claims["status"] == "INCOMPLETE"


def test_new_packet_bootstraps_independent_replay_from_approved_contract(launch, monkeypatch):
    import distr.core.db as database
    from distr.core.kanban import closeout
    from distr.core.mempalace.selfimprove import review_gates

    selection = {"command": "pytest {tests}", "named": ["tests/test_widget.py::test_widget"],
                 "import_regex": "widget"}
    with launch.provider() as db:
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["contract"]["revert_test"] = selection
        ticket.context_notes = json.dumps(notes)
        db.commit()
    session_id = start(launch)
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    packet = json.loads((directory / "validation.json").read_bytes())
    assert packet["checker"] == {}
    monkeypatch.setattr(review_gates, "_trusted_repository", lambda supplied: str(launch.folder))
    replay = review_gates._replay_config(directory, packet)
    assert replay["repo"] == str(launch.folder)
    assert replay["tests"] == selection
    monkeypatch.setattr(closeout, "get_session", launch.provider)
    monkeypatch.setattr(database, "get_session", launch.provider)
    monkeypatch.setattr(validation, "_check_source_turn", lambda *args: None)
    monkeypatch.setattr(validation, "_check_launch", lambda *args: None)
    monkeypatch.setattr(validation, "_g1", lambda *args: None)
    monkeypatch.setattr(review_gates, "_criteria", lambda *args: "pass")
    def literal_script(script, arguments, timeout, *, directory, packet, gate):
        packet["checker"]["runs"][gate] = validation.record_checker_run(directory,
            "synthetic literal replay", subprocess.CompletedProcess([], 0, "{}", ""),
            packet["checker"]["session_id"])
        return "pass"
    monkeypatch.setattr(review_gates, "_script", literal_script)
    observed = []
    def mechanical(check, scratch, candidate, actual):
        observed.append(actual)
        return "pass"
    monkeypatch.setattr(review_gates, "_evaluate", mechanical)
    closeout.rerun_closeout(directory, packet)
    assert len(observed) == 3 and all(actual["tests"] == selection for actual in observed)
    assert packet["independent_mechanical"]["execution_session_id"] != session_id


@pytest.mark.parametrize("valid", [True, False])
def test_replay_metadata_fallback_requires_actual_successful_matching_revert_receipt(launch, monkeypatch, valid):
    from distr.core.mempalace.selfimprove import review_gates

    start(launch)
    directory = validation.ticket_evidence_dir(launch.ticket_id)
    packet = json.loads((directory / "validation.json").read_bytes())
    selection = {"command": "pytest {tests}", "named": ["tests/test_widget.py::test_widget"]}
    packet["proof"]["revert_check"] = canonical_packet._artifact(directory, "revert-bootstrap", {
        "check": "revert_test", "result": "pass", "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "base_commit": packet["base_commit"], "fix_commit": packet["head_commit"] if valid else "b" * 40,
        "suite_passed": True, "clean_candidate_before": True, "execution_config": selection})
    monkeypatch.setattr(review_gates, "_trusted_repository", lambda supplied: str(launch.folder))
    replay = review_gates._replay_config(directory, packet)
    assert (replay.get("tests") == selection) is valid


def test_worker_context_comes_from_immutable_launch_not_current_worker_claim(launch, monkeypatch):
    import distr.core.db as database
    from distr.core.kanban.canonical_launch import worker_contract_context

    monkeypatch.setattr(database, "get_session", launch.provider)
    identity = start(launch)
    with launch.provider() as db:
        ticket = db.get(KanbanTicket, launch.ticket_id)
        notes = json.loads(ticket.context_notes)
        notes["contract"]["read_only"] = True
        ticket.context_notes = json.dumps(notes)
        db.commit()
    context = worker_contract_context(identity)
    payload = json.loads(context.split("\n", 1)[1])
    assert payload["contract"]["read_only"] is False
    assert payload["source_quote"] == "Fix the widget.\nKeep ABC-123 verbatim."
    assert payload["contract"]["criteria"]["1"]["command"] == "check widget"
    assert "before-fix reproduction before editing" in context


@pytest.mark.parametrize("location", ["output", "evidence", "canonical_evidence"])
def test_structured_native_or_cli_result_retains_only_canonical_map(location):
    payload = {"proof": {"revert_check": {"file": "observed.json", "sha256": "a" * 64}}}
    raw = ({"output": json.dumps({"canonical_evidence": payload})} if location == "output" else
           {"evidence": {"canonical_evidence": payload}} if location == "evidence" else
           {"canonical_evidence": payload})
    assert canonical_packet.result_evidence(raw) == {"canonical_evidence": payload}
    assert canonical_packet.result_evidence({"output": "INCOMPLETE"}) == {}
