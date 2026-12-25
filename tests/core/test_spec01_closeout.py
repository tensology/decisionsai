"""Synthetic Spec 01 closeout: receipts, retries and truthful dispatch results."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core.initiative import approval_notice as an, pi_write_proposals as pw


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path))
    monkeypatch.setattr(an, "primary_surface", lambda **kw: "remote")
    monkeypatch.setattr(an, "_closed_ticket_ids", lambda: set())
    monkeypatch.setattr(an, "_deliver", Mock(return_value=True))
    monkeypatch.setattr(pw, "_report", Mock())
    monkeypatch.setattr(pw, "_default_notify", Mock(return_value={"ok": True, "message_id": 44, "chat_id": 55}))
    monkeypatch.setattr(pw, "_default_edit_card", Mock(return_value=True))
    monkeypatch.setattr(pw, "_default_post_incoming", Mock(return_value={"id": 99}))
    monkeypatch.setattr(pw, "_default_accept_incoming", Mock(return_value={"ok": True}))
    monkeypatch.setattr(pw, "_default_dismiss_incoming", Mock(return_value={"ok": True}))


def proposal():
    pw._announce(701, 91, "Fixture", "Fix checkout", "Fix the fixture checkout", source_chat_id=None,
                 notify=None, post_incoming=None, sync=True)
    return 701


def test_telegram_primary_completion_is_delivered_and_retryable(monkeypatch):
    from distr.core.initiative import outcome_flow
    monkeypatch.setattr(an, "_deliver", original_deliver)
    send = Mock(side_effect=[False, True])
    monkeypatch.setattr(outcome_flow, "send_telegram", send)
    assert not an.inform_after("Moved fixture ticket to QA", key="move", surface="telegram")["sent"]
    assert an.inform_after("Moved fixture ticket to QA", key="move", surface="telegram")["sent"]
    assert not an.inform_after("Moved fixture ticket to QA", key="move", surface="telegram")["sent"]
    assert send.call_count == 2
    send.assert_called_with("Moved fixture ticket to QA.", require_toggle=False)


original_deliver = an._deliver


def test_nudge_is_consumed_only_after_delivery(monkeypatch):
    deliver = Mock(side_effect=[False, True])
    monkeypatch.setattr(an, "_deliver", deliver)
    assert not an.ask_once("ask", "Approve fixture?", surface="remote")["sent"]
    assert an.ask_once("ask", "Approve fixture?", surface="remote")["sent"]
    assert not an.ask_once("ask", "Approve fixture?", surface="remote")["first"]
    assert deliver.call_count == 2


def test_suppressed_nudge_does_not_consume_delivery(monkeypatch):
    assert not an.ask_once("ask", "Approve?", deliver=False)["sent"]
    assert an.ask_once("ask", "Approve?")["sent"]


def test_failed_card_does_not_claim_waiting_in_telegram_and_retries(monkeypatch):
    notify = Mock(side_effect=[False, {"ok": True, "message_id": 44, "chat_id": 55}])
    monkeypatch.setattr(pw, "_default_notify", notify)
    tid = proposal()
    assert pw.get(tid)["card_delivery"] == "failed"
    assert "card is waiting in Telegram" not in pw._proposal_ask(tid)
    assert "unconfirmed" in pw._proposal_ask(tid)
    assert an._deliver.call_count == 0
    pw.retry_deliveries()
    assert pw.get(tid)["card_delivery"] == "sent"
    assert "card is waiting in Telegram" in pw._proposal_ask(tid)
    assert an._deliver.call_count == 1
    pw.retry_deliveries()
    assert notify.call_count == 2 and an._deliver.call_count == 1


def test_mirror_requires_id_and_retries_before_presence_ask(monkeypatch):
    post = Mock(side_effect=[{}, {"id": 99}])
    monkeypatch.setattr(pw, "_default_post_incoming", post)
    tid = proposal()
    assert pw.get(tid)["mirror_delivery"] == "failed"
    assert "Tensology copy is waiting for delivery" in pw._proposal_ask(tid)
    assert an._deliver.call_count == 0
    pw.retry_deliveries()
    assert pw.get(tid)["mirror_delivery"] == "sent"
    assert an._deliver.call_count == 1
    assert post.call_args.args[1] == f"pi-write-{tid}"


def test_queue_acceptance_requires_correlated_telegram_receipt(monkeypatch):
    from distr.core.initiative import outcome_flow
    monkeypatch.setattr(pw, "_default_notify", Mock(return_value={"ok": False, "queued": True}))
    tid = proposal()
    pw.retry_deliveries()
    assert pw._default_notify.call_count == 1
    assert pw.get(tid)["card_delivery"] == "queued"
    assert an._deliver.call_count == 0
    outcome_flow.record_card_message(f"pi-write:{tid}", 44, 55)
    assert pw.get(tid)["card_delivery"] == "sent"
    assert an._deliver.call_count == 1


@pytest.mark.parametrize("result", ["could not start", {"status": "failed", "message": "could not start"}, None])
def test_failed_dispatch_is_not_marked_dispatched(monkeypatch, result):
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
    tid = proposal()
    monkeypatch.setattr(KanbanTicketTool, "_action_send_to_cli", Mock(return_value=result))
    reply = pw.decide(tid, "approve", source="remote")
    assert "could not be started" in reply["text"]
    assert pw.get(tid)["status"] == "pending"
    assert not pw.get(tid).get("dispatched")
    assert pw._default_accept_incoming.call_count == 0


@pytest.mark.parametrize("status, started", [("accepted", True), ("queued", False)])
def test_dispatch_receipt_and_failed_mirror_retry_without_redispatch(monkeypatch, status, started):
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
    tid = proposal()
    send = Mock(return_value={"status": status, "started": started,
                             "message": "Working on it." if started else "Queued, waiting on execution startup."})
    monkeypatch.setattr(KanbanTicketTool, "_action_send_to_cli", send)
    accept = Mock(side_effect=[RuntimeError("fixture outage"), {"ok": True}])
    monkeypatch.setattr(pw, "_default_accept_incoming", accept)
    reply = pw.decide(tid, "approve", source="remote")
    assert pw.get(tid)["dispatched"] and pw.get(tid)["dispatch_status"] == status
    assert ("Working on it" in reply["text"]) == started
    assert "mirror_decision" not in pw.get(tid)
    pw.retry_deliveries()
    assert pw.get(tid)["mirror_decision"] == "approved"
    pw.decide(tid, "approve", source="remote")
    assert send.call_count == 1 and accept.call_count == 2


def test_failed_decline_and_card_edit_remain_retryable(monkeypatch):
    tid = proposal()
    dismiss = Mock(side_effect=[False, {"ok": True}])
    edit = Mock(side_effect=[False, True])
    monkeypatch.setattr(pw, "_default_dismiss_incoming", dismiss)
    monkeypatch.setattr(pw, "_default_edit_card", edit)
    pw.decide(tid, "decline")
    assert not pw.get(tid)["card_resolved"]
    assert "mirror_decision" not in pw.get(tid)
    pw.retry_deliveries()
    assert pw.get(tid)["card_resolved"] and pw.get(tid)["mirror_decision"] == "declined"


@pytest.mark.parametrize("quote, turn", [(None, None), ("Fix the banner", None),
                                       ("What happens if I fix the banner?", "turn-17"),
                                       ("Just commenting: fix the banner someday", "turn-17")])
def test_proposal_request_gate_runs_before_ticket_write(monkeypatch, quote, turn):
    monkeypatch.setattr("distr.core.work_intake.service.current_request_source", lambda *a, **kw: {})
    monkeypatch.setattr("distr.core.db.get_session", lambda: pytest.fail("invalid source must not open a writing session"))
    result = pw.file_write_proposal(91, "Fixture", "Fix the banner", source_request_quote=quote, source_turn_id=turn)
    assert result["status"] == "blocked"
    assert not pw._load()


def test_stale_unrelated_manager_message_is_not_a_card_receipt(monkeypatch):
    from distr.core.initiative import outcome_flow
    monkeypatch.setattr(outcome_flow, "_telegram_manager", lambda: SimpleNamespace(
        send_to_telegram=Mock(return_value=True), last_telegram_message_id=888, last_telegram_chat_id=55))
    record = Mock()
    monkeypatch.setattr(outcome_flow, "record_card_message", record)
    assert outcome_flow.send_telegram("fixture card", settings={}, require_toggle=False,
                                     interaction_token="oc-card:pi-write:701")
    record.assert_not_called()


def test_concurrent_nudges_send_once(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    deliver = Mock(return_value=True)
    monkeypatch.setattr(an, "_deliver", deliver)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: an.ask_once("fixture-key", "Approve fixture?"), range(4)))
    assert sum(row["sent"] for row in results) == 1
    assert deliver.call_count == 1


@pytest.mark.parametrize("quote", ["create a Jira ticket for Decisions about TTS cutting out",
                                  "Create tickets to copy the banner to both shops",
                                  "Swap the payment provider", "Write the checkout regression test"])
def test_request_gate_accepts_existing_explicit_work_forms(quote):
    from distr.core.work_intake.service import request_precondition_error
    assert request_precondition_error(quote, "fixture-turn") is None



def test_legacy_card_without_delivery_evidence_is_not_resent(monkeypatch):
    pw._save({"700": {"status": "pending", "title": "Old fixture card", "project": "Fixture"}})
    proposal()
    pw.retry_deliveries()
    assert pw._default_notify.call_count == 1



def test_terminal_failed_mirror_is_not_created_as_new_pending_work(monkeypatch):
    monkeypatch.setattr(pw, "_default_post_incoming", Mock(return_value={}))
    tid = proposal()
    pw.decide(tid, "decline")
    pw.retry_deliveries()
    assert pw._default_post_incoming.call_count == 1


def test_late_card_receipt_expires_stale_proposal_without_new_ask(monkeypatch):
    import time
    from distr.core.initiative import outcome_flow
    monkeypatch.setattr(pw, "_default_notify", Mock(return_value={"ok": False, "queued": True}))
    tid = proposal()
    pw._set_delivery(tid, created=time.time() - 49 * 3600)
    outcome_flow.record_card_message(f"pi-write:{tid}", 44, 55)
    assert pw.get(tid)["status"] == "expired"
    assert an._deliver.call_count == 0


def test_queued_edit_waits_for_receipt_and_failed_edit_retries(monkeypatch):
    tid = proposal()
    edit = Mock(return_value={"ok": False, "queued": True})
    monkeypatch.setattr(pw, "_default_edit_card", edit)
    pw.decide(tid, "decline")
    assert not pw.get(tid)["card_resolved"]
    pw.retry_deliveries()
    assert edit.call_count == 1
    pw.record_card_edit(tid, failed=True)
    pw.retry_deliveries()
    assert edit.call_count == 2
    pw.record_card_edit(tid, message_id=44, chat_id=55)
    pw.record_card_edit(tid, failed=True)
    pw.retry_deliveries()
    assert pw.get(tid)["card_resolved"] and edit.call_count == 2


def test_synchronous_edit_receipt_is_not_overwritten_as_queued(monkeypatch):
    tid = proposal()
    def edit(*a, **kw):
        pw.record_card_edit(tid, message_id=44, chat_id=55)
        return {"ok": False, "queued": True}
    monkeypatch.setattr(pw, "_default_edit_card", edit)
    pw.decide(tid, "decline")
    assert pw.get(tid)["card_resolved"]


import asyncio
import contextlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.work_intake.service import (
    record_ticket_request, request_precondition_error, ticket_execution_precondition_error,
)


@pytest.fixture
def execution_store(monkeypatch, tmp_path):
    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    @contextlib.contextmanager
    def session():
        with factory() as db:
            yield db
            db.commit()
    monkeypatch.setattr("distr.core.db.get_session", session)
    with session() as db:
        board = KanbanBoard(name="Synthetic closeout")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog")
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(title="Repair synthetic banner", lane_id=lane.id)
        record_ticket_request(ticket, "Fix the synthetic banner", "turn-17")
        db.add(ticket)
        db.flush()
        ticket_id = ticket.id
    yield session, ticket_id
    engine.dispose()


@pytest.mark.parametrize("quote,turn", [
    ("Fix the banner", None), ("", "17"),
    ("Just commenting: fix the banner someday", "17"),
    ("What would happen if we fix the banner?", "17"),
    ("If you take a look at the banner, you could fix it", "17"),
    ("Go. Start ticket #449 now. Actually, don't start it yet.", "17"),
])
def test_request_precondition_rejects_missing_and_conversation(quote, turn):
    assert request_precondition_error(quote, turn)


def test_request_precondition_preserves_verbatim_source(execution_store):
    session, tid = execution_store
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        quote = "Please fix the banner.\nKeep its existing text."
        record_ticket_request(ticket, quote, "17")
        assert json.loads(ticket.context_notes)["source_request"]["source_request_quote"] == quote
        assert request_precondition_error(quote, "17") is None


@pytest.mark.parametrize("quote", [
    "run ticket 362",
    "start the PMC footer ticket",
    "go on 335",
    "Go. Start ticket #449 now. I approve the work. Fix the registration form. Keep changes local.",
])
def test_plain_imperative_start_is_a_request(quote):
    assert request_precondition_error(quote, "human-turn") is None


def test_legacy_human_start_records_the_stored_turn(execution_store):
    from distr.core.db import Chat
    session, tid = execution_store
    quote = f"run ticket {tid}"
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        ticket.context_notes = "{}"
        thread = Chat(title="Synthetic conversation")
        db.add(thread)
        db.flush()
        turn = Chat(parent_id=thread.id, input=quote)
        db.add(turn)
        db.flush()
        chat_id, turn_id = thread.id, turn.id
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, chat_id=chat_id, turn_id=turn_id,
                                                   claim=True, dispatch_owner="session:17") is None
    with session() as db:
        source = json.loads(db.get(KanbanTicket, tid).context_notes)["source_request"]
        assert source == {"source_request_quote": quote, "source_turn_id": turn_id}


def test_legacy_approval_and_dispatch_claim_commit_together(execution_store):
    from sqlalchemy import event
    from distr.core.db import Chat

    session, tid = execution_store
    quote = f"run ticket {tid}"
    with session() as db:
        db.get(KanbanTicket, tid).context_notes = "{}"
        thread = Chat(title="Concurrent start")
        db.add(thread)
        db.flush()
        turn = Chat(parent_id=thread.id, input=quote)
        db.add(turn)
        db.flush()
        chat_id, turn_id = thread.id, turn.id

    competing = []

    def claim_after_commit(_):
        with session() as contender:
            competing.append(ticket_execution_precondition_error(
                contender, tid, claim=True, dispatch_owner="session:second",
            ))

    with session() as first:
        event.listen(first, "after_commit", claim_after_commit, once=True)
        assert ticket_execution_precondition_error(
            first, tid, chat_id=chat_id, turn_id=turn_id,
            claim=True, dispatch_owner="session:first",
        ) is None

    assert len(competing) == 1
    assert isinstance(competing[0], str) and "already been dispatched" in competing[0]
    with session() as db:
        notes = json.loads(db.get(KanbanTicket, tid).context_notes)
        assert notes["source_request"] == {"source_request_quote": quote, "source_turn_id": turn_id}
        assert notes["dispatch"]["owner"] == "session:first"


def test_ui_ticket_start_records_displayed_ticket_and_runs(execution_store):
    from distr.core.work_intake.service import record_ui_ticket_request
    session, tid = execution_store
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        ticket.context_notes = "{}"
        ticket.title, ticket.description = "Synthetic banner", "Displayed description"
        record_ui_ticket_request(ticket, "/tickets/tickets/{ticket_id}/send-to-cli")
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, claim=True, dispatch_owner="session:17") is None
        source = json.loads(db.get(KanbanTicket, tid).context_notes)["source_request"]
        assert source["source_request_quote"] == "Synthetic banner\nDisplayed description"
        assert source["source_turn_id"].startswith("ui:/tickets/tickets/{ticket_id}/send-to-cli:")
        assert source["origin"] == "ui"


def test_legacy_automation_is_queued_before_any_worker(monkeypatch, execution_store):
    from distr.core.project_cli_backends import registry
    session, tid = execution_store
    with session() as db:
        db.get(KanbanTicket, tid).context_notes = "{}"
    monkeypatch.setattr(registry, "get_backend", lambda *a: pytest.fail("queued work must not spawn"))
    result = asyncio.run(registry.run_project_task(SimpleNamespace(id=9), "automated retry", ticket_id=tid))
    assert result.waits_for_human and not result.error
    assert result.evidence == {"status": "queued", "waiting_for": "owner_go", "ticket_id": tid,
                               "message": f"Queued, waiting on the owner's go for ticket #{tid}."}
    assert result.output == result.evidence["message"]


def test_agent_creation_still_requires_source():
    with pytest.raises(ValueError, match="original request"):
        record_ticket_request(KanbanTicket(title="Synthetic ticket"), "", None)


@pytest.mark.parametrize("origin", ["conversation", "ui"])
def test_legacy_human_start_reaches_native_worker(monkeypatch, execution_store, origin):
    from distr.core.db import Chat
    from distr.core.work_intake.service import record_ui_ticket_request
    from distr.core.turn_runtime import service
    from distr.core.turn_runtime.contracts import ModelRoute, TurnRequest, TurnScope, TurnResult
    from distr.core.turn_runtime.recovery import RecoveryJournal
    session, tid = execution_store
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        ticket.context_notes = "{}"
        thread = Chat(title="Synthetic start")
        db.add(thread)
        db.flush()
        turn = Chat(parent_id=thread.id, input=f"run ticket {tid}")
        db.add(turn)
        db.flush()
        chat_id, turn_id = thread.id, turn.id
        if origin == "ui":
            record_ui_ticket_request(ticket, "/synthetic/start")
    calls = []
    class Runtime:
        async def execute(self, request, **kwargs):
            calls.append(request.scope.ticket_id)
            return TurnResult(True, "native", "pi", "synthetic", output="Synthetic work ran")
    monkeypatch.setattr(service, "select_turn_runtime_id", lambda *a: "native")
    monkeypatch.setattr(service, "get_turn_runtime", lambda *a, **kw: Runtime())
    monkeypatch.setattr(service, "_create_native_execution_session", lambda *a: 991)
    monkeypatch.setattr(service, "_record_native_certification", lambda *a: None)
    monkeypatch.setattr(RecoveryJournal, "seed", lambda *a: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.complete_execution_session", lambda *a, **kw: None)
    request = TurnRequest("run synthetic work", SimpleNamespace(id=9), ModelRoute(model="synthetic"),
                          TurnScope(chat_id=chat_id, project_id=9, ticket_id=tid, turn_id=turn_id))
    result = asyncio.run(service.execute_turn(request))
    assert result.success and calls == [tid]


def test_common_boundary_claim_has_one_ticket_key(execution_store):
    session, tid = execution_store
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, claim=True, dispatch_owner="workflow:3") is None
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, dispatch_owner="workflow:3") is None
        assert "already been dispatched" in ticket_execution_precondition_error(db, tid, dispatch_owner="session:9")
        assert json.loads(db.get(KanbanTicket, tid).context_notes)["dispatch"]["key"] == f"pi-write-dispatch-{tid}"


@pytest.mark.parametrize("terminal_status", ["failed", "completed"])
def test_explicit_retry_transfers_only_the_latest_eligible_direct_claim(execution_store, terminal_status):
    from distr.core.db import Chat
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.work_intake.service import authorize_direct_ticket_retry

    session, tid = execution_store
    with session() as db:
        root = Chat(title="Synthetic retry thread", project_id=9)
        db.add(root)
        db.flush()
        chat_id = root.id
        worker = ProjectExecutionSession(
            ticket_id=tid, project_id=9, route_backend="pi", route_type="cli",
            status="running", origin="development", input_packet=json.dumps({"chat_id": chat_id}),
        )
        db.add(worker)
        db.flush()
        owner = f"session:{worker.id}"
        worker_id = worker.id
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, claim=True, dispatch_owner=owner) is None
    with session() as db, pytest.raises(ValueError, match="latest failed"):
        authorize_direct_ticket_retry(db, tid, chat_id, 9)
    with session() as db:
        worker = db.get(ProjectExecutionSession, worker_id)
        worker.status = terminal_status
        worker.completed_at = utc_now_naive()
        db.get(KanbanTicket, tid).workflow_status = terminal_status
        if terminal_status == "completed":
            worker.output_packet = json.dumps({"completion_review": {"verification": {"status": "passed"}}})
    if terminal_status == "completed":
        with session() as db, pytest.raises(ValueError, match="missing the new QA contract"):
            authorize_direct_ticket_retry(db, tid, chat_id, 9)
        with session() as db:
            ticket = db.get(KanbanTicket, tid)
            notes = json.loads(ticket.context_notes)
            notes["contract"] = {"defect": True, "visual": False, "high_risk": True, "read_only": False}
            ticket.context_notes = json.dumps(notes)
    with session() as db, pytest.raises(ValueError, match="latest failed"):
        authorize_direct_ticket_retry(db, tid, 99, 9)
    with session() as db:
        assert f"marked {terminal_status}" in ticket_execution_precondition_error(db, tid, dispatch_owner="session:99")
    with session() as db:
        assert authorize_direct_ticket_retry(db, tid, chat_id, 9) == owner
        turn = Chat(parent_id=chat_id, input=f"Retry ticket #{tid}", params=json.dumps(
            {"development_turn": {"retry_dispatch_owner": owner}}))
        db.add(turn)
        db.flush()
        turn_id = turn.id
    with session() as db:
        assert f"marked {terminal_status}" in ticket_execution_precondition_error(db, tid, dispatch_owner="session:99")
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, chat_id=chat_id, turn_id=turn_id) is None
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, chat_id=chat_id, turn_id=turn_id,
                                                   claim=True, dispatch_owner="session:99") is None
    with session() as db:
        assert "already been dispatched" in ticket_execution_precondition_error(
            db, tid, chat_id=chat_id, turn_id=turn_id, dispatch_owner="session:100")


def test_explicit_retry_replaces_only_an_owned_interrupted_workflow(execution_store):
    from distr.core.db import Chat
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    from distr.core.work_intake.service import authorize_direct_ticket_retry

    session, tid = execution_store
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        ticket.linked_project_id = 9
        root = Chat(title="Recovery thread", project_id=9,
                    params=json.dumps({"development": {"ticket_id": tid}}))
        workflow = AutoWorkflow(name="Interrupted")
        db.add_all([root, workflow])
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, position=0, name="Saved step")
        db.add(step)
        db.flush()
        recovery = {"project_id": 9, "waiting_kind": "restart_recovery",
                    "restart_recovery": {"step_id": step.id}, "cancel_source": "operator"}
        run = AutoWorkflowRun(workflow_id=workflow.id, ticket_id=tid, board_id=ticket.lane.board_id,
                              current_step_id=step.id, status="cancelled", completed_at=utc_now_naive(),
                              run_data=json.dumps(recovery))
        db.add(run)
        db.flush()
        worker = ProjectExecutionSession(
            ticket_id=tid, project_id=9, origin="kanban_ticket",
            workflow_id=workflow.id, step_id=step.id, run_id=run.id, status="cancelled",
            completed_at=utc_now_naive(), input_packet=json.dumps({"chat_id": root.id, "board_id": run.board_id}),
        )
        owner = f"workflow:{run.id}"
        db.add(worker)
        db.flush()
        root_id, worker_id, run_id = root.id, worker.id, run.id
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, claim=True, dispatch_owner=owner) is None
        db.get(KanbanTicket, tid).workflow_status = "cancelled"

    with session() as db:
        with pytest.raises(ValueError):
            authorize_direct_ticket_retry(db, tid, root_id, 9)
        with pytest.raises(ValueError):
            authorize_direct_ticket_retry(db, tid, root_id, 10, allow_interrupted_workflow=True)
        with pytest.raises(ValueError):
            authorize_direct_ticket_retry(db, tid, root_id + 99, 9, allow_interrupted_workflow=True)
        run = db.get(AutoWorkflowRun, run_id)
        run.run_data = json.dumps({**recovery, "waiting_kind": "step_review"})
        with pytest.raises(ValueError):
            authorize_direct_ticket_retry(db, tid, root_id, 9, allow_interrupted_workflow=True)
        run.run_data = json.dumps(recovery)
        assert authorize_direct_ticket_retry(db, tid, root_id, 9, allow_interrupted_workflow=True) == owner
        turn = Chat(parent_id=root_id, input="Continue", params=json.dumps(
            {"development_turn": {"retry_dispatch_owner": owner}}))
        db.add(turn)
        db.flush()
        turn_id = turn.id
        assert "marked cancelled" in ticket_execution_precondition_error(
            db, tid, chat_id=root_id, turn_id=turn_id, dispatch_owner="session:99")
        turn.input = f"Retry ticket #{tid}"

    with session() as db:
        assert ticket_execution_precondition_error(db, tid, chat_id=root_id, turn_id=turn_id) is None
        assert ticket_execution_precondition_error(
            db, tid, chat_id=root_id, turn_id=turn_id, claim=True, dispatch_owner="session:99") is None
    with session() as db:
        assert db.get(KanbanTicket, tid).workflow_status is None
        assert db.get(ProjectExecutionSession, worker_id).status == "cancelled"
        assert db.get(AutoWorkflowRun, run_id).status == "cancelled"
        assert "already been dispatched" in ticket_execution_precondition_error(
            db, tid, chat_id=root_id, turn_id=turn_id, dispatch_owner="session:100")


@pytest.mark.parametrize("lane_name", ["Complete", "Deprecated", "Cancelled", "Archived"])
def test_common_boundary_rejects_closed_ticket(execution_store, lane_name):
    session, tid = execution_store
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        db.get(KanbanLane, ticket.lane_id).name = lane_name
        assert "closed" in ticket_execution_precondition_error(db, tid)


@pytest.mark.parametrize("state", ["merged", "archived_board", "closed_lane", "cancelled_run"])
def test_ineligible_ticket_does_not_wait_for_or_record_approval(execution_store, monkeypatch, state):
    session, tid = execution_store
    monkeypatch.setattr(
        "distr.core.work_intake.service._record_human_ticket_start",
        lambda *a, **kw: pytest.fail("ineligible ticket must not ask for or record approval"),
    )
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        ticket.context_notes = "{}"
        lane = db.get(KanbanLane, ticket.lane_id)
        if state == "merged":
            canonical = KanbanTicket(title="Canonical work", lane_id=lane.id)
            db.add(canonical)
            db.flush()
            ticket.merged_into_ticket_id = canonical.id
            expected = f"Ticket #{tid} was merged into #{canonical.id}."
        elif state == "cancelled_run":
            ticket.workflow_status = "cancelled"
            expected = "The previous execution is marked cancelled. Review its result before retrying."
        else:
            if state == "archived_board":
                db.get(KanbanBoard, lane.board_id).archived = True
            else:
                lane.name = "Complete"
            expected = "The ticket is closed, deprecated or archived."
        assert ticket_execution_precondition_error(db, tid) == expected
        assert ticket.context_notes == "{}"


def test_design_coverage_does_not_count_merged_duplicates(execution_store):
    from distr.gui.web.routes.development.planning_designs import _board_tickets

    session, tid = execution_store
    with session() as db:
        canonical = db.get(KanbanTicket, tid)
        lane = db.get(KanbanLane, canonical.lane_id)
        board_id = lane.board_id
        db.add(KanbanTicket(title="Misplaced duplicate", lane_id=lane.id, merged_into_ticket_id=tid))
    assert [ticket["id"] for ticket in _board_tickets(board_id)] == [tid]


@pytest.mark.parametrize("alive,timer,expected", [(False, True, False), (True, False, False), (True, True, True)])
def test_only_live_process_and_running_timer_move_ticket(monkeypatch, execution_store, alive, timer, expected):
    from distr.core.project_cli_backends.registry import _confirm_ticket_execution_started
    from distr.core.project_cli_backends.base import ProjectTask
    session, tid = execution_store
    moves = []
    monkeypatch.setattr("distr.core.kanban.ticket_work_thread.start_ticket_run_time", lambda cid: timer)
    monkeypatch.setattr("distr.core.kanban.lifecycle.move_ticket_to_delivery_lane", lambda db, tid, lane: moves.append(lane))
    monkeypatch.setattr("distr.core.initiative.job_progress.report", lambda *a, **kw: None)
    task = ProjectTask(project_id=1, project_name="fixture", folder="/tmp", instruction="Fix banner",
                       ticket_id=tid, chat_id=7, execution_session_id=9)
    assert _confirm_ticket_execution_started(task, SimpleNamespace(returncode=None if alive else 1)) is expected
    assert moves == (["In Progress"] if expected else [])


def test_direct_registry_dispatch_rejects_missing_request_before_backend(monkeypatch, execution_store):
    from distr.core.project_cli_backends import registry
    session, tid = execution_store
    with session() as db:
        db.get(KanbanTicket, tid).context_notes = ""
    monkeypatch.setattr(registry, "get_backend", lambda *a: pytest.fail("provider must not start"))
    project = SimpleNamespace(id=9)
    result = asyncio.run(registry.run_project_task(project, "Generated worker instruction", ticket_id=tid))
    assert not result.success and not result.error and result.waits_for_human
    assert result.evidence["status"] == "queued"


def test_structured_dispatch_failure_does_not_claim_acceptance(monkeypatch):
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool
    tool = KanbanTicketTool()
    monkeypatch.setattr(KanbanTicketTool, "_dispatch_cli_ticket", lambda *a, **kw: {"status": "failed", "message": "could not start"})
    assert tool._action_send_to_cli(999, approved=True, structured=True)["status"] == "failed"


def test_timer_failure_stops_spawned_worker_before_running_notice(monkeypatch):
    from distr.core.project_cli_backends import registry
    stopped, events = [], []
    monkeypatch.setattr(registry, "_confirm_ticket_execution_started", lambda *a: False)
    async def abort(process):
        stopped.append(process)
    monkeypatch.setattr(registry, "_abort_oneshot_process", abort)
    process = SimpleNamespace(pid=120, returncode=None)
    with pytest.raises(ValueError, match="timer"):
        asyncio.run(registry._confirm_spawned_execution(SimpleNamespace(ticket_id=999), process, events.append))
    assert stopped == [process] and events == []


def test_claim_requires_nonempty_owner(execution_store):
    session, tid = execution_store
    with session() as db:
        assert "owner" in ticket_execution_precondition_error(db, tid, claim=True)


def test_native_direct_boundary_rejects_missing_source(monkeypatch, execution_store):
    from distr.core.turn_runtime import service
    from distr.core.turn_runtime.contracts import TurnRequest, TurnScope, ModelRoute
    session, tid = execution_store
    with session() as db:
        db.get(KanbanTicket, tid).context_notes = ""
    class Runtime:
        async def execute(self, *a, **kw):
            pytest.fail("native provider must not execute an unquoted request")
    monkeypatch.setattr(service, "select_turn_runtime_id", lambda *a: "native")
    monkeypatch.setattr(service, "get_turn_runtime", lambda *a, **kw: Runtime())
    request = TurnRequest(instruction="Generated instruction", project=SimpleNamespace(id=9),
                          route=ModelRoute(), scope=TurnScope(chat_id=7, project_id=9, ticket_id=tid))
    result = asyncio.run(service.execute_turn(request))
    assert result.status == "queued" and result.waits_for_human and not result.error
    assert result.output == f"Queued, waiting on the owner's go for ticket #{tid}."


def test_native_timer_failure_releases_only_unused_dispatch_claim(monkeypatch, execution_store):
    from distr.core.turn_runtime import service
    from distr.core.turn_runtime.contracts import (TurnRequest, TurnScope, ModelRoute, TurnEvent,
                                                   TurnEventKind, TurnStatus, TurnCancelled)
    from distr.core.turn_runtime.recovery import RecoveryJournal
    session, tid = execution_store
    class Runtime:
        async def execute(self, request, *, on_event, **kw):
            on_event(TurnEvent(kind=TurnEventKind.STATUS, status=TurnStatus.THINKING,
                               summary="Thinking through request", runtime_id="native"))
            pytest.fail("timer failure must stop native work")
    monkeypatch.setattr(service, "select_turn_runtime_id", lambda *a: "native")
    monkeypatch.setattr(service, "get_turn_runtime", lambda *a, **kw: Runtime())
    monkeypatch.setattr(service, "_create_native_execution_session", lambda request: 991)
    monkeypatch.setattr(RecoveryJournal, "seed", lambda self: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.append_execution_event", lambda *a, **kw: True)
    monkeypatch.setattr("distr.core.kanban.project_execution.cancel_execution_session", lambda *a: None)
    monkeypatch.setattr("distr.core.project_cli_backends.registry._confirm_ticket_execution_started", lambda *a: False)
    request = TurnRequest(instruction="Fix synthetic banner", project=SimpleNamespace(id=9),
                          route=ModelRoute(), scope=TurnScope(chat_id=7, project_id=9, ticket_id=tid))
    with pytest.raises(TurnCancelled, match="timer"):
        asyncio.run(service.execute_turn(request))
    with session() as db:
        assert "dispatch" not in json.loads(db.get(KanbanTicket, tid).context_notes)


def test_actual_missing_timer_record_never_moves_ticket(execution_store, monkeypatch):
    from distr.core.project_cli_backends.registry import _confirm_ticket_execution_started
    session, tid = execution_store
    moves = []
    monkeypatch.setattr("distr.core.kanban.lifecycle.move_ticket_to_delivery_lane", lambda *a: moves.append(a))
    task = SimpleNamespace(ticket_id=tid, chat_id=9999, execution_session_id=991)
    assert not _confirm_ticket_execution_started(task, SimpleNamespace(returncode=None))
    assert moves == []


def test_native_exception_fallback_retains_live_session_and_one_dispatch(monkeypatch, execution_store):
    from dataclasses import replace
    from distr.core.turn_runtime import service
    from distr.core.turn_runtime.contracts import (TurnRequest, TurnScope, ModelRoute, TurnResult, TurnEvent,
                                                   TurnEventKind, TurnStatus)
    from distr.core.turn_runtime.recovery import RecoveryJournal
    session, tid = execution_store
    state = {"status": "queued", "completed": [], "fallbacks": 0}
    class Primary:
        async def execute(self, request, *, on_event, **kw):
            on_event(TurnEvent(kind=TurnEventKind.STATUS, status=TurnStatus.THINKING,
                               summary="Thinking", runtime_id="native"))
            raise ConnectionError("Connection refused")
    class Fallback:
        async def execute(self, request, *, on_event, **kw):
            assert state["status"] == "running" and not state["completed"]
            with session() as db:
                assert json.loads(db.get(KanbanTicket, tid).context_notes)["dispatch"] == {
                    "key": f"pi-write-dispatch-{tid}", "owner": "session:991"}
            state["fallbacks"] += 1
            return TurnResult(success=True, runtime_id="native", backend_id="pi", model="fallback", output="Completed synthetic repair")
    def append(*a, **kw):
        if kw.get("update_session_status"):
            state["status"] = kw["status"]
        return True
    monkeypatch.setattr(service, "select_turn_runtime_id", lambda *a: "native")
    monkeypatch.setattr(service, "get_turn_runtime", lambda *a, request: Primary() if request.route.model == "primary" else Fallback())
    monkeypatch.setattr(service, "_configured_provider_fallback", lambda request, **kw: replace(request, route=replace(request.route, model="fallback")))
    monkeypatch.setattr(service, "_create_native_execution_session", lambda request: 991)
    monkeypatch.setattr(service, "_record_native_certification", lambda *a: None)
    monkeypatch.setattr(service, "_emit_failover_notice", lambda *a: None)
    monkeypatch.setattr(RecoveryJournal, "seed", lambda self: None)
    monkeypatch.setattr("distr.core.kanban.project_execution.append_execution_event", append)
    monkeypatch.setattr("distr.core.kanban.project_execution.complete_execution_session", lambda *a, **kw: state["completed"].append(kw))
    monkeypatch.setattr("distr.core.project_cli_backends.registry._confirm_ticket_execution_started", lambda *a: True)
    request = TurnRequest(instruction="Fix banner", project=SimpleNamespace(id=9), route=ModelRoute(model="primary"),
                          scope=TurnScope(chat_id=7, project_id=9, ticket_id=tid, turn_id=17))
    result = asyncio.run(service.execute_turn(request))
    assert result.success and result.execution_session_id == 991
    assert state["fallbacks"] == 1 and len(state["completed"]) == 1 and state["completed"][0]["success"]


@pytest.mark.parametrize("parent_status,parent_chat,parent_turn,accepted", [
    ("running", 7, 17, True), ("completed", 7, 17, False),
    ("running", 8, 17, False), ("running", 7, 18, False),
])
def test_cli_fallback_owner_requires_matching_live_parent(monkeypatch, execution_store, parent_status, parent_chat, parent_turn, accepted):
    from distr.core.project_cli_backends import registry
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.planning.prerequisites import PlanPrerequisiteError
    session, tid = execution_store
    with session() as db:
        db.add(ProjectExecutionSession(id=991, project_id=9, ticket_id=tid, status=parent_status,
                                      input_packet=json.dumps({"chat_id": parent_chat, "turn_id": parent_turn})))
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, claim=True, dispatch_owner="session:991") is None
    def stop_after_guard(*a, **kw):
        raise PlanPrerequisiteError("synthetic stop after accepted continuation")
    monkeypatch.setattr("distr.core.planning.prerequisites.require_plan_prerequisites", stop_after_guard)
    result = asyncio.run(registry.run_project_task(
        SimpleNamespace(id=9), "Fix banner", ticket_id=tid, chat_id=7, turn_id=17,
        adapter_options={"_continuation_session_id": 991}))
    assert ("accepted continuation" in result.error) is accepted
    if not accepted:
        assert "does not match a live ticket execution" in result.error


def test_telegram_card_edit_preserves_its_receipt_token(monkeypatch):
    import queue
    from distr.core.integrations.telegram.sender import TelegramSenderMixin
    sender = SimpleNamespace(telegram_user_id=71, _message_queue=queue.Queue())
    assert TelegramSenderMixin.edit_telegram_message(
        sender, "Approved. Queued, waiting on startup.", message_id=84,
        interaction_token="oc-card:pi-write-edit:51")
    frame = sender._message_queue.get_nowait()
    assert frame == {"type": "edit_message", "text": "Approved. Queued, waiting on startup.",
                     "message_id": 84, "chat_id": 71, "reply_markup": {"inline_keyboard": []},
                     "client_message_id": "oc-card:pi-write-edit:51"}


def test_outcome_card_edit_forwards_receipt_token(monkeypatch):
    from unittest.mock import Mock
    from distr.core.initiative import outcome_flow
    manager = SimpleNamespace(edit_telegram_message=Mock(return_value=True))
    monkeypatch.setattr(outcome_flow, "_telegram_manager", lambda: manager)
    assert outcome_flow.edit_telegram("Declined.", message_id=84, settings={}, require_toggle=False,
                                      interaction_token="oc-card:pi-write-edit:51")
    assert manager.edit_telegram_message.call_args.kwargs["interaction_token"] == "oc-card:pi-write-edit:51"


@pytest.mark.parametrize("receipt,failed", [("message_sent", False), ("message_edited", False), ("error", True)])
def test_telegram_card_edit_receipts_route_to_proposal_ledger(monkeypatch, receipt, failed):
    from unittest.mock import Mock
    from distr.core.integrations.telegram.manager import TelegramWebSocketManager
    from distr.core.initiative import pi_write_proposals
    record = Mock()
    monkeypatch.setattr(pi_write_proposals, "record_card_edit", record, raising=False)
    receiver = SimpleNamespace(_mark_socket_heartbeat_seen=lambda: None)
    TelegramWebSocketManager._on_message(receiver, json.dumps({
        "type": receipt, "client_message_id": "oc-card:pi-write-edit:51",
        "telegram_message_id": 84, "chat_id": 71,
    }))
    record.assert_called_once_with(51, failed=failed)



def test_dispatch_claim_and_release_preserve_ticket_freshness(execution_store):
    from distr.core.work_intake.service import release_ticket_dispatch
    session, tid = execution_store
    with session() as db:
        original = db.get(KanbanTicket, tid).modified_date
    with session() as db:
        assert ticket_execution_precondition_error(db, tid, claim=True, dispatch_owner="session:17") is None
    with session() as db:
        assert db.get(KanbanTicket, tid).modified_date == original
        release_ticket_dispatch(db, tid, "session:17")
    with session() as db:
        assert db.get(KanbanTicket, tid).modified_date == original



def test_direct_registry_rechecks_proposal_age_before_backend(monkeypatch, execution_store):
    import time
    from distr.core.project_cli_backends import registry
    session, tid = execution_store
    pw._save({str(tid): {"status": "approved", "created": time.time() - 49 * 3600}})
    monkeypatch.setattr(registry, "get_backend", lambda *a: pytest.fail("stale work must not start"))
    result = asyncio.run(registry.run_project_task(SimpleNamespace(id=9), "Fix the fixture banner", ticket_id=tid))
    assert not result.success and "48h" in result.error


@pytest.mark.parametrize("surface", ["harness", "cli_runtime"])
def test_legacy_queued_outcome_survives_cli_handoff_without_worker(monkeypatch, execution_store, surface):
    from distr.core.project_cli_backends import registry
    from distr.core.project_cli_backends.harness import HarnessContext, HarnessStatus, dispatch_harness
    from distr.core.turn_runtime.cli_harness import CliHarnessTurnRuntime
    from distr.core.turn_runtime.contracts import ModelRoute, TurnRequest, TurnScope
    session, tid = execution_store
    with session() as db:
        db.get(KanbanTicket, tid).context_notes = "{}"
    monkeypatch.setattr(registry, "get_backend", lambda *a: pytest.fail("queued work must not spawn a worker"))
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    project = SimpleNamespace(id=9)
    if surface == "harness":
        handle = asyncio.run(dispatch_harness(HarnessContext(project, "Automated retry", "pi", ticket_id=tid)))
        assert handle.status == HarnessStatus.WAITING_HUMAN
        assert handle.evidence["waiting_for"] == "owner_go"
        result = handle.normalized_result
    else:
        request = TurnRequest("Automated retry", project, ModelRoute(backend_id="pi"),
                              TurnScope(chat_id=7, project_id=9, ticket_id=tid))
        result = asyncio.run(CliHarnessTurnRuntime().execute(request))
    assert result.status == "queued" and result.waits_for_human
    assert not result.success and not result.error
    assert result.evidence["status"] == "queued" and result.evidence["waiting_for"] == "owner_go"
    assert result.output == f"Queued, waiting on the owner's go for ticket #{tid}."


def test_ui_start_preserves_existing_original_request_and_turn(execution_store):
    from distr.core.work_intake.service import record_ui_ticket_request, ticket_request_source
    session, tid = execution_store
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        original = ticket_request_source(ticket)
        record_ui_ticket_request(ticket, "/synthetic/human-start")
        assert ticket_request_source(ticket) == original


@pytest.mark.parametrize("explicit_turn", [True, False])
def test_hidden_generated_start_cannot_authorize_legacy_ticket(monkeypatch, execution_store, explicit_turn):
    from distr.core.db import Chat
    from distr.core.work_intake.service import current_request_source
    session, tid = execution_store
    with session() as db:
        ticket = db.get(KanbanTicket, tid)
        ticket.context_notes = "{}"
        thread = Chat(title="Synthetic workflow")
        db.add(thread)
        db.flush()
        turn = Chat(parent_id=thread.id, input=f"run ticket {tid}", is_hidden=True)
        db.add(turn)
        db.flush()
        chat_id, turn_id = thread.id, turn.id
        thread.params = json.dumps({"active_turn_chat_row_id": turn_id})
    with session() as db:
        assert current_request_source(chat_id, session=db) == {}
        result = ticket_execution_precondition_error(db, tid, chat_id=chat_id,
            turn_id=turn_id if explicit_turn else None)
        assert result["status"] == "queued" and result["waiting_for"] == "owner_go"
        assert json.loads(db.get(KanbanTicket, tid).context_notes).get("source_request") is None


@pytest.mark.parametrize("headers,expected", [
    ({}, False),
    ({"sec-fetch-site": "same-origin", "sec-fetch-mode": "cors", "origin": "http://localhost:8765"}, True),
    ({"sec-fetch-site": "same-origin", "sec-fetch-mode": "cors", "origin": "http://localhost:9999"}, False),
    ({"sec-fetch-site": "cross-site", "sec-fetch-mode": "cors", "origin": "http://localhost:8765"}, False),
])
def test_only_browser_ui_requests_can_record_ui_start(headers, expected):
    from starlette.requests import Request
    from distr.core.kanban.lane_history import request_is_browser_ui
    request = Request({"type": "http", "scheme": "http", "server": ("localhost", 8765),
                       "path": "/api/tickets/tickets", "query_string": b"",
                       "headers": [(key.encode(), value.encode()) for key, value in headers.items()]})
    assert request_is_browser_ui(request) is expected
