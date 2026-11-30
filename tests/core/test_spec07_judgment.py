"""Fresh judgement uses mocked inference, synthetic evidence and an in-memory database."""
import contextlib
import asyncio
import hashlib
import json
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.projects import Project
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.kanban import judgment, validation, closeout
from distr.core.turn_runtime.contracts import ModelResponse
from distr.core.workflow.run_limits import RunLimits


@pytest.fixture
def review(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    @contextlib.contextmanager
    def session():
        with factory() as db:
            yield db
            db.commit()
    monkeypatch.setattr(judgment, "get_session", session)
    monkeypatch.setattr("distr.core.db.get_session", session)
    monkeypatch.setattr(judgment, "load_settings_from_db", lambda: {})
    monkeypatch.setattr(judgment, "run_limits_for_scope", lambda **kwargs: RunLimits(300, 40, 1800))
    with session() as db:
        project = Project(name="Synthetic", folder_location="/synthetic/original")
        board, chat = KanbanBoard(name="Synthetic"), Chat(title="Synthetic source")
        db.add_all([project, board, chat])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Synthetic widget", lane_id=lane.id, linked_project_id=project.id,
                              source_chat_id=chat.id)
        db.add(ticket)
        db.flush()
        worker = ProjectExecutionSession(ticket_id=ticket.id, project_id=project.id, route_backend="openai",
                                         selected_model="gpt-5.2", route_type="native_turn", status="completed",
                                         completed_at=utc_now_naive())
        db.add(worker)
        db.flush()
        ids = {"ticket_id": ticket.id, "project_id": project.id, "board_id": board.id}
        worker_id, chat_id = worker.id, chat.id
    text = "Synthetic widget criterion passed."
    path = tmp_path / "criterion.txt"
    path.write_text(text)
    reference = {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    claims_path = tmp_path / "claims.json"
    claims_path.write_text(json.dumps({"items": [{"id": "1", "state": "done"}]}))
    claims_ref = {"file": claims_path.name, "sha256": hashlib.sha256(claims_path.read_bytes()).hexdigest()}
    g2_output = json.dumps({"check": "revert_test", "result": "pass", "clean_candidate_before": True,
                            "base_commit": "a" * 40, "fix_commit": "b" * 40})
    mechanical = {gate: validation.record_checker_run(tmp_path, f"check {gate}",
                  subprocess.CompletedProcess([], 0, g2_output if gate == "G2" else "", ""),
                  "mechanical-checker") for gate in validation.CORE_GATES}
    packet = {**ids, "launch": {"session_id": worker_id}, "base_commit": "a" * 40, "head_commit": "b" * 40,
              "worker": {"session_id": "worker-execution", "provider": "openai"},
              "contract": {"high_risk": False, "visual": False, "defect": False, "read_only": False,
                           "land_on": None, "environments": ["dev"], "criteria": {"1": {"command": "check widget"}}},
              "proof": {"diff": reference}, "report": {"inputs": {"claims": claims_ref, "run": reference, "ancestry": reference}},
              "checker": {"session_id": "mechanical-checker", "runs": mechanical}}
    def seal_mechanical():
        output = {"input_sha256": closeout.input_digest(packet), "gates": dict.fromkeys(validation.CORE_GATES, "pass"),
                  "process_receipts": {"G2": validation._read_json(validation._artifact(tmp_path, mechanical["G2"]))},
                  "criteria": {"1": {"check": "criterion", "criterion_id": "1", "head_commit": packet["head_commit"],
                                     "command": "check widget", "exit_code": 0, "result": "pass", "confinement": "os_scratch_only",
                                     "environment": "dev", "configuration_sha256": {},
                                     "started_at_utc": "2026-11-30T10:00:00+00:00", "completed_at_utc": "2026-11-30T10:00:01+00:00"}}}
        with session() as db:
            row = ProjectExecutionSession(ticket_id=ids["ticket_id"], project_id=ids["project_id"],
                                          route_type="validation_mechanical", status="completed",
                                          completed_at=utc_now_naive(), output_packet=json.dumps(output))
            db.add(row)
            db.flush()
            closeout._bind(tmp_path, packet, row.id, output)
    seal_mechanical()
    monkeypatch.setattr(validation, "_check_trusted_launch", lambda *args: None)
    monkeypatch.setattr(judgment, "read_canonical_launch", lambda *args: {"execution_root": "/synthetic/isolated"})
    route = Mock(return_value={"backend": "pi", "model_provider": "anthropic", "model": "claude-sonnet-4-5",
                               "scope_evidence": {"source": "git_diff"}})
    monkeypatch.setattr(judgment, "select_checker_model", route)
    citations = {gate: {"artifact": reference, "quote": text} for gate in validation.CORE_GATES}
    inference = Mock(return_value=ModelResponse(text=json.dumps({"judgment": "pass", "citations": citations})))
    model = Mock(return_value=SimpleNamespace(_complete_sync=inference))
    monkeypatch.setattr(judgment, "create_native_model_adapter", model)
    yield SimpleNamespace(directory=tmp_path, packet=packet, session=session, inference=inference,
                          model=model, route=route, reference=reference, citations=citations, chat_id=chat_id,
                          seal_mechanical=seal_mechanical)
    engine.dispose()


def test_fresh_provider_receives_only_canonical_evidence_and_no_tools(review):
    packet = judgment.ensure_judgment(review.directory, review.packet)
    review.model.assert_called_once_with(provider="anthropic", model="claude-sonnet-4-5", settings={})
    review.inference.assert_called_once()
    messages, tools, delta = review.inference.call_args.args
    assert len(messages) == 2 and tools == [] and delta is None
    assert "Synthetic widget criterion passed." in json.dumps(messages)
    assert packet["checker"]["session_id"] == "mechanical-checker"
    assert packet["checker"]["provider"] == "anthropic"
    assert review.route.call_args.kwargs["repo_path"] == "/synthetic/isolated"
    with review.session() as db:
        row = db.get(ProjectExecutionSession, packet["checker"]["execution_session_id"])
        assert row.route_type == "validation_judgment" and row.status == "completed"
        context = json.loads(row.input_packet)
        assert set(context) == {"canonical_packet", "head_commit"}
        assert validation._read_json(validation._artifact(review.directory, context["canonical_packet"])) == validation.judgment_input(packet)
    validation._g5(review.directory, packet)
    judgment.ensure_judgment(review.directory, packet)
    review.inference.assert_called_once()


@pytest.mark.parametrize("response", [
    ModelResponse(text="not JSON"), ModelResponse(text="{}"), ModelResponse(text="{}", finish_reason="refusal"),
])
def test_invalid_or_refused_model_output_cannot_pass(review, response):
    review.inference.return_value = response
    with pytest.raises(validation.ValidationBlocked):
        judgment.ensure_judgment(review.directory, review.packet)
    assert "execution_session_id" not in review.packet["checker"]
    with review.session() as db:
        row = db.query(ProjectExecutionSession).filter_by(route_type="validation_judgment").one()
        assert row.status == "blocked" and row.completed_at is not None


def test_citation_must_be_exact_supplied_artifact(review):
    review.citations["G1"]["quote"] = "fabricated evidence"
    review.inference.return_value = ModelResponse(text=json.dumps({"judgment": "pass", "citations": review.citations}))
    with pytest.raises(validation.ValidationBlocked):
        judgment.ensure_judgment(review.directory, review.packet)


def test_actual_failed_judgement_is_recorded_and_cannot_pass(review):
    review.inference.return_value = ModelResponse(text=json.dumps({"judgment": "fail", "citations": review.citations}))
    with pytest.raises(validation.ValidationBlocked):
        judgment.ensure_judgment(review.directory, review.packet)
    with review.session() as db:
        row = db.query(ProjectExecutionSession).filter_by(route_type="validation_judgment").one()
        assert row.status == "failed"
        assert json.loads(row.output_packet)["judgment"] == "fail"


def test_sdk_retries_are_disabled_and_scope_limits_are_used(review):
    client = Mock()
    review.model.return_value = SimpleNamespace(_complete_sync=review.inference, _client=client)
    judgment.ensure_judgment(review.directory, review.packet)
    client.with_options.assert_called_once_with(max_retries=0, timeout=1800)


def test_sync_lane_gate_can_run_inside_an_async_workflow(review):
    async def workflow():
        return judgment.ensure_judgment(review.directory, review.packet)
    packet = asyncio.run(workflow())
    assert packet["checker"]["provider"] == "anthropic"
    review.inference.assert_called_once()


def test_high_risk_requires_real_owner_turn_and_never_calls_model(review):
    packet = review.packet
    packet["contract"]["high_risk"] = True
    review.seal_mechanical()
    with pytest.raises(validation.ValidationBlocked):
        judgment.ensure_judgment(review.directory, packet)
    with review.session() as db:
        turn = Chat(parent_id=review.chat_id, input=f"Verify ticket #{packet['ticket_id']} at {packet['head_commit']}")
        db.add(turn)
        db.flush()
        turn_id = turn.id
    packet["checker"].update(kind="owner", owner_turn_id=turn_id)
    assert judgment.ensure_judgment(review.directory, packet) is packet
    review.model.assert_not_called()


def test_worker_history_is_rejected_before_model_creation(review):
    review.packet["worker"]["transcript"] = "Never include this worker conversation."
    with pytest.raises(validation.ValidationBlocked, match="worker history"):
        judgment.ensure_judgment(review.directory, review.packet)
    review.model.assert_not_called()


def test_artifact_changed_between_digest_check_and_read_is_not_sent(review, monkeypatch):
    original = validation._artifact
    def changed(directory, reference):
        path = original(directory, reference)
        if reference == review.reference:
            path.write_text("changed synthetic evidence")
        return path
    monkeypatch.setattr(validation, "_artifact", changed)
    with pytest.raises(validation.ValidationBlocked, match="changed while being read"):
        judgment._artifacts(review.directory, {"criterion": review.reference})
    review.model.assert_not_called()


def test_packet_changed_during_inference_cannot_pass(review):
    def changed(*args):
        review.packet["head_commit"] = "c" * 40
        return ModelResponse(text=json.dumps({"judgment": "pass", "citations": review.citations}))
    review.inference.side_effect = changed
    with pytest.raises(validation.ValidationBlocked):
        judgment.ensure_judgment(review.directory, review.packet)
    assert "execution_session_id" not in review.packet["checker"]


def test_noncooperative_provider_stops_without_waiting_for_thread(review, monkeypatch):
    release, finished = threading.Event(), threading.Event()
    def blocked(*args):
        try:
            release.wait(5)
            return ModelResponse(text="{}")
        finally:
            finished.set()
    review.inference.side_effect = blocked
    monkeypatch.setattr(judgment, "run_limits_for_scope", lambda **kwargs: RunLimits(0.02, 40, 0.02))
    started = time.monotonic()
    try:
        with pytest.raises(validation.ValidationBlocked):
            judgment.ensure_judgment(review.directory, review.packet)
        assert time.monotonic() - started < 1
        with review.session() as db:
            row = db.query(ProjectExecutionSession).filter_by(route_type="validation_judgment").one()
            outcome = json.loads(row.output_packet)
            assert row.status == "incomplete"
            assert outcome["incomplete_report"]["thread_termination"] == "unconfirmed"
            assert db.get(KanbanTicket, review.packet["ticket_id"]).workflow_status == "INCOMPLETE"
    finally:
        release.set()
        assert finished.wait(1)
