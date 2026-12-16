"""Telegram policy tests use only a fake queue and a fake transport."""
from queue import Queue
from contextlib import contextmanager
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core import telegram_run_record as records


@pytest.fixture
def player1sport_report():
    return """I'm starting the scheduled database load and first checking that the virtualenv and working directory are intact.

The environment is healthy, so I'm running the load now — it dumps and downloads both databases and usually takes several minutes.

50% done. The command finished cleanly, so now I'm running the verification checks as separate steps — the log for errors and pending migrations, then the live databases.

85% done. All checks have passed, so I'm recording this run in the automation memory and taking a quick look at backup and disk state.

100% done. The database load succeeded and your local copies of both Player1Sport databases now match production.

The command dumped both remote databases, saved fresh local backups first, restored them, and ran migrations. All eleven apps reported nothing to apply, so your local schema stays aligned with the remote. I confirmed both databases are genuinely populated: nineteen tables in the default database and thirty-seven in the data database.

Each check ran as its own step and all passed — no tracebacks or error lines in the output, migrations fully applied, both databases live, and no stray dump files left in the project directory. This run did no pruning, since the oldest retained backup is from 28 November and still inside the seven-day window. Six backups remain at about 4.5 GB, and disk sits at 125 GB free. The only messages were the usual SSH post-quantum key-exchange warnings.

Nothing in the repository changed; I only updated the automation's memory with this run. No input needed from you."""


@pytest.fixture
def lifecycle_events():
    return [
        ("execution_message_start", "running", "PASS: [REDACTED]"),
        ("execution_backend_finished", "running", "backend_finished"),
        ("execution_turn_end", "running", "Worker is processing project context."),
        ("execution_agent_end", "running", "agent_end"),
        ("execution_session_completed", "completed", "Project execution session completed."),
        ("execution_message_end", "running", "- Run SUCCEEDED: database load\n" + "raw log detail\n" * 713),
    ]


@pytest.fixture
def transport(monkeypatch):
    from distr.core import signals

    queue = Queue()
    monkeypatch.setattr(signals, "get_agent_event_queue", lambda: queue)
    monkeypatch.setattr(records, "_NOTICES", {})
    monkeypatch.setattr(records, "_CARD_CONTEXT", {})
    monkeypatch.setattr(records, "_run_context", lambda *a: ([], "", ""))
    monkeypatch.setattr("distr.core.workflow.run_control.record_stop_notice_receipt", Mock(return_value=True))
    from distr.core.initiative import job_progress
    job_progress.reset_for_tests()
    manager = Mock()
    now = [100.0]
    batch = records.TelegramRunRecord(manager, clock=lambda: now[0], schedule=lambda *args: None)

    def drain():
        while not queue.empty():
            event, payload = queue.get_nowait()
            assert event == "telegram_run_record"
            batch.update(**payload)
            batch.receipt(payload["key"], 901)
        now[0] += 6
        for key in batch.runs:
            batch.flush(key)
    return manager, drain, queue


def assert_short_human(text):
    assert len(text) < 480
    assert 1 <= len(re.split(r"(?<=[.!?])\s+", text)) <= 3
    for forbidden in ("execution_", "thread_response", "thread_status", "(done)", "(running)", "(completed)",
                      "→", "Harness pi dispatch", "backend_finished", "agent_end", "PASS:", "Run SUCCEEDED",
                      "Checks were skipped", "Here's what the agent reported", "%", "I'm starting", "raw log"):
        assert forbidden not in text


@pytest.mark.parametrize("wrapped", [False, True], ids=["raw", "wrapped"])
def test_player1sport_terminal_summary(transport, player1sport_report, wrapped):
    manager, drain, _ = transport
    report = player1sport_report
    if wrapped:
        report = ("100% done. Checks were skipped: none applied in this project.\n\n"
                  "Here's what the agent reported, which I haven't confirmed myself yet:\n" + report)
    records.record_run_update(execution_session_id=701, event_type="thread_response", status="completed", summary=report)
    drain()
    manager.send_to_telegram.assert_called_once()
    manager.edit_telegram_message.assert_not_called()
    text = manager.send_to_telegram.call_args.kwargs["text"]
    assert_short_human(text)
    assert text == ("The database load succeeded and your local copies of both Player1Sport databases now match production. "
                    "Nothing needs you.")
    assert report.endswith(player1sport_report)  # Telegram never rewrites the thread report.


def test_execution_frames_are_silent_alone_and_before_final(transport, lifecycle_events, player1sport_report):
    manager, drain, queue = transport
    for event, status, summary in lifecycle_events:
        records.record_run_update(execution_session_id=701, event_type=event, status=status, summary=summary)
        assert queue.empty()
        drain()
        manager.send_to_telegram.assert_not_called()
    records.record_run_update(execution_session_id=701, event_type="thread_response", status="completed", summary=player1sport_report)
    drain()
    manager.send_to_telegram.assert_called_once()
    assert_short_human(manager.send_to_telegram.call_args.kwargs["text"])


@pytest.mark.parametrize("event", ["execution_dispatched", "execution_new_frame", "thread_status", "worker_progress", "step_completed", "dispatch_completed"])
def test_progress_and_dispatch_are_silent(transport, event):
    manager, drain, queue = transport
    records.record_run_update(run_id=701, event_type=event, status="completed",
                              summary="Harness pi dispatch → done. 85% done. The database load succeeded.")
    assert queue.empty()
    drain()
    manager.send_to_telegram.assert_not_called()


def test_duplicate_terminal_events_share_run_and_session(transport, player1sport_report):
    manager, drain, _ = transport
    for event, ids in [
        ("worker_completed", {"run_id": 701}),
        ("thread_response", {"run_id": 701, "execution_session_id": 900}),
        ("thread_response", {"execution_session_id": 900}),
        ("workflow_run_completed", {"run_id": 701}),
    ]:
        records.record_run_update(**ids, event_type=event, status="completed", summary=player1sport_report)
        drain()
    manager.send_to_telegram.assert_called_once()
    manager.edit_telegram_message.assert_not_called()


def test_success_notice_keeps_verified_outcome():
    text = records._telegram_summary("Checkout changes verified.", "success", title="Checkout")
    assert text == "Checkout changes verified. Nothing needs you."


@pytest.mark.parametrize("report", ["Checkout changes were not verified.", "No checkout changes were verified."])
def test_success_notice_omits_unverified_outcome(report):
    assert records._telegram_summary(report, "success", title="Checkout") == ""


@pytest.fixture
def failure_report():
    return "85% done. The database load failed because the production database could not be reached.\nTraceback (most recent call last):\n" + "raw log detail\n" * 713


def test_failure_is_one_plain_sentence(transport, failure_report):
    manager, drain, _ = transport
    for event in ["worker_failed", "thread_response", "workflow_run_failed"]:
        records.record_run_update(run_id=701, event_type=event, status="failed", summary=failure_report)
        drain()
    manager.send_to_telegram.assert_called_once()
    text = manager.send_to_telegram.call_args.kwargs["text"]
    assert text == "The database load failed because the production database could not be reached."
    assert_short_human(text)


@pytest.fixture
def needs_input_report():
    return "50% done. Please confirm which production database I should load.\nexecution_turn_end (running): waiting"


def test_needs_input_is_one_plain_request(transport, needs_input_report):
    manager, drain, _ = transport
    for event in ["needs_input", "thread_response", "thread_status"]:
        records.record_run_update(run_id=701, event_type=event, status="waiting", summary=needs_input_report)
        drain()
    manager.send_to_telegram.assert_called_once()
    text = manager.send_to_telegram.call_args.kwargs["text"]
    assert text == "Please confirm which production database I should load."
    assert_short_human(text)


def test_log_only_completion_waits_for_real_report(transport, player1sport_report):
    manager, drain, _ = transport
    records.record_run_update(run_id=701, event_type="worker_completed", status="completed",
                              summary="- Run SUCCEEDED: private log\nPASS: [REDACTED]")
    drain()
    manager.send_to_telegram.assert_not_called()
    records.record_run_update(run_id=701, event_type="thread_response", status="completed", summary=player1sport_report)
    drain()
    manager.send_to_telegram.assert_called_once()


def test_required_check_remains_plain(transport):
    manager, drain, _ = transport
    records.record_run_update(run_id=701, event_type="thread_response", status="completed",
                              summary="100% done. Checks were skipped: Required database verification did not run.\n"
                              "The database load finished.")
    drain()
    text = manager.send_to_telegram.call_args.kwargs["text"]
    assert "Required database verification did not run." in text
    assert "Nothing needs you" not in text
    assert_short_human(text)


def test_silent_frames_correlate_workflow_and_session(transport, player1sport_report):
    manager, drain, _ = transport
    records.record_run_update(run_id=701, execution_session_id=900, event_type="execution_dispatched", status="running")
    for ids in [{"run_id": 701}, {"execution_session_id": 900}]:
        records.record_run_update(**ids, event_type="thread_response", status="completed", summary=player1sport_report)
        drain()
    manager.send_to_telegram.assert_called_once()
    manager.edit_telegram_message.assert_not_called()


def test_input_then_completion_keeps_alias_deduplication(transport, player1sport_report, needs_input_report):
    manager, drain, _ = transport
    records.record_run_update(run_id=701, execution_session_id=900, event_type="needs_input", status="waiting", summary=needs_input_report)
    drain()
    assert records.has_run_notice(["run:701"])
    assert not records.has_run_notice(["run:701"], kinds={"success", "failure"})
    for ids in [{"execution_session_id": 900}, {"run_id": 701}, {"execution_session_id": 900}]:
        records.record_run_update(**ids, event_type="thread_response", status="completed", summary=player1sport_report)
        drain()
    assert records.has_run_notice(["run:701"], kinds={"success", "failure"})
    # One request, one outcome, even when the source switches identity.
    assert manager.send_to_telegram.call_count + manager.edit_telegram_message.call_count == 2


@pytest.mark.parametrize("summary", ["Workflow run finished with status: completed.", "Project execution session completed."])
def test_generic_terminal_status_does_not_consume_report(transport, player1sport_report, summary):
    manager, drain, _ = transport
    records.record_run_update(run_id=701, event_type="worker_completed", status="completed", summary=summary)
    drain()
    manager.send_to_telegram.assert_not_called()
    records.record_run_update(run_id=701, event_type="thread_response", status="completed", summary=player1sport_report)
    drain()
    manager.send_to_telegram.assert_called_once()


def test_failed_queue_can_retry_final_notice(transport, monkeypatch, player1sport_report):
    from distr.core import signals

    manager, drain, queue = transport
    rejected = Mock()
    rejected.put.side_effect = RuntimeError("transport unavailable")
    monkeypatch.setattr(signals, "get_agent_event_queue", lambda: rejected)
    records.record_run_update(run_id=701, event_type="thread_response", status="completed", summary=player1sport_report)
    monkeypatch.setattr(signals, "get_agent_event_queue", lambda: queue)
    records.record_run_update(run_id=701, event_type="thread_response", status="completed", summary=player1sport_report)
    drain()
    manager.send_to_telegram.assert_called_once()


CATALOG_RESULT = (
    "The run completed in one pass, the catalog pipeline resumed and finished, and two new shares were logged, "
    "but the archive drive is nearly full, which puts the next run at risk."
)
RAW_EMAIL_STOP = (
    "Execution #1283 INCOMPLETE (failed). Pi reported workflow status failed; the step was not completed.\n"
    "Checkpoint step: unavailable. Elapsed seconds: 132.\n"
    "Last tool: {'name': 'ls', 'status': 'completed', 'arguments': '[REDACTED]', 'started_at': None, "
    "'ended_at': '2026-11-30T08:01:54.413070', 'in_flight': False}. Last file: unavailable. Last test: unavailable."
)


def assert_no_internal_text(text):
    for forbidden in ("Bash", "running Queued", "Picked up:", "[REDACTED]", "Execution #", "INCOMPLETE",
                      "Last tool:", "Last file:", "Last test:", "Checkpoint", "Elapsed seconds", "{", "}",
                      "Please check the report in Decisions", "1282", "1283"):
        assert forbidden not in text


def run_context(run_id, session_id):
    if session_id == 1282:
        return ["turn:589:2870"], "Update Richard reel catalog daily", ""
    return ["turn:590:2871"], "Email action items", "Scheduled triage did not run because no Gmail tool was exposed."


def test_catalog_card_is_edited_once_and_false_block_does_not_contradict_it(transport, monkeypatch):
    from distr.core.initiative import job_progress as jp
    manager, drain, _ = transport
    monkeypatch.setattr(records, "_run_context", run_context)
    monkeypatch.setattr(records, "_boilerplate_only_block", lambda sid: sid == 1282)
    monkeypatch.setattr(jp, "enabled", lambda: True)
    monkeypatch.setattr(jp, "_schedule", lambda key: None)
    monkeypatch.setattr(jp, "_remote_active", lambda: True)
    monkeypatch.setattr(jp, "_remote_push", lambda payload: True)
    monkeypatch.setattr(jp, "_telegram_edit", lambda text, mid, chat: manager.edit_telegram_message(text, message_id=mid))
    jp.report("turn:589:2870", "picked_up", "the work run started", title="Update Richard reel catalog daily")
    job = jp.get_job("turn:589:2870")
    job.message_id = 19549
    job.sent_text = "Update Richard reel catalog daily - working\n09:45 Picked up: the work run started\n09:45 running Queued\n09:49 running Bash x13"
    records.record_run_update(execution_session_id=1282, event_type="thread_response", status="completed", summary=CATALOG_RESULT)
    drain()
    assert jp.flush(job.key) == "telegram"
    final = manager.edit_telegram_message.call_args.args[0]
    assert "Richard reel catalog daily" in final and "completed in one pass" in final
    assert "two new shares" in final and "please free some space before the next run" in final
    assert "Nothing needs you" not in final
    assert_no_internal_text(final)
    manager.send_to_telegram.assert_not_called()
    records.record_run_update(execution_session_id=1282, event_type="thread_status", status="blocked",
                              summary="Required verification has not passed. Inspect the recorded checks and rerun them.")
    drain()
    manager.edit_telegram_message.assert_called_once()
    jp.reset_for_tests()


def test_consecutive_catalog_and_gmail_failure_are_separate_plain_messages(transport, monkeypatch):
    manager, drain, _ = transport
    monkeypatch.setattr(records, "_run_context", run_context)
    records.record_run_update(execution_session_id=1282, event_type="thread_response", status="completed", summary=CATALOG_RESULT)
    drain()
    records.record_run_update(execution_session_id=1283, event_type="thread_response", status="failed",
                              summary="The run failed. Please check the report in Decisions.")
    drain()
    records.record_run_update(execution_session_id=1283, event_type="failed", status="failed", summary=RAW_EMAIL_STOP)
    drain()
    assert manager.send_to_telegram.call_count == 2
    manager.edit_telegram_message.assert_not_called()
    catalog, email = [call.kwargs["text"] for call in manager.send_to_telegram.call_args_list]
    assert "Richard" in catalog and "failed" not in catalog
    assert "Email action items" in email and "work did not get done" in email
    assert "mailbox access was unavailable" in email and "reconnect Gmail" in email
    assert_no_internal_text(catalog)
    assert_no_internal_text(email)


def test_first_catalog_notice_with_false_block_keeps_success_and_disk_action(transport, monkeypatch):
    manager, drain, _ = transport
    monkeypatch.setattr(records, "_run_context", lambda *a: (
        [], "Update Richard reel catalog daily", "Required verification has not passed. Inspect the recorded checks and rerun them."))
    monkeypatch.setattr(records, "_boilerplate_only_block", lambda sid: True)
    records.record_run_update(execution_session_id=1282, event_type="thread_response", status="blocked", summary=CATALOG_RESULT)
    drain()
    text = manager.send_to_telegram.call_args.kwargs["text"]
    assert "completed in one pass" in text and "please free some space" in text
    assert "failed" not in text and "Required verification" not in text
    assert_no_internal_text(text)


def test_shared_record_replaces_input_instead_of_appending_results(transport, player1sport_report, needs_input_report):
    manager, drain, _ = transport
    records.record_run_update(run_id=701, event_type="needs_input", status="waiting", summary=needs_input_report)
    drain()
    records.record_run_update(run_id=701, event_type="thread_response", status="completed", summary=player1sport_report)
    drain()
    final = manager.edit_telegram_message.call_args.args[0]
    assert "Please confirm" not in final and "database load succeeded" in final


def test_incomplete_notice_uses_shared_summary_and_retains_structured_evidence(transport, monkeypatch):
    from distr.core.workflow import run_control
    manager, drain, _ = transport
    manager.telegram_user_id = "12345"
    monkeypatch.setattr(records, "_run_context", run_context)
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app", lambda: manager)
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route", lambda **kwargs: Mock(surface="telegram"))
    saved = []
    monkeypatch.setattr(run_control, "persist_stop_packet", lambda report: saved.append(dict(report)))
    monkeypatch.setattr(run_control, "_save_notice_routing", lambda report, delivery: delivery)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kwargs: None)
    report = dict(execution_session_id=1283, state="failed", reason="Pi reported workflow status failed; the step was not completed.",
                  checkpoint_step_id=None, elapsed_seconds=132, last_tool={"name": "ls", "arguments": "[REDACTED]"},
                  last_file=None, last_test=None, stopped_at="2026-11-30T08:02:17")
    delivery = run_control.publish_incomplete(report)
    drain()
    assert delivery["channel"] == "telegram" and delivery["state"] == "queued"
    manager.send_to_telegram.assert_called_once()
    final = manager.send_to_telegram.call_args.kwargs["text"]
    assert "Email action items" in final and "mailbox access was unavailable" in final
    assert_no_internal_text(final)
    assert saved[-1]["last_tool"]["name"] == "ls"
    assert saved[-1]["elapsed_seconds"] == 132


@pytest.mark.parametrize("instruction,boilerplate", [
    ("Resume the Richard reel catalog daily pipeline and report the results.", True),
    ("Resume the pipeline and run the production build and browser check.", False),
    ("Fix the catalog scheduler.", False),
])
def test_only_operational_request_can_dismiss_boilerplate_block(monkeypatch, instruction, boilerplate):
    from distr.core.db import Chat
    from distr.core.db.kanban import ProjectExecutionSession
    preamble = ("[DECISIONS DEVELOPMENT THREAD]\nCompletion evidence: run each required test, build, lint or browser check.\n\n"
                "Current user instruction:\n")
    rows = {
        (ProjectExecutionSession, 1282): SimpleNamespace(input_packet=json.dumps({"chat_id": 589, "turn_id": 2870})),
        (Chat, 2870): SimpleNamespace(input=preamble + instruction),
    }
    @contextmanager
    def session():
        yield SimpleNamespace(get=lambda model, key: rows.get((model, key)))
    monkeypatch.setattr("distr.core.db.get_session", session)
    assert records._boilerplate_only_block(1282) is boilerplate


def test_run_identity_and_cause_come_from_its_own_thread(monkeypatch):
    from distr.core.db import Chat
    from distr.core.db.kanban import ProjectExecutionSession
    rows = {
        (ProjectExecutionSession, 1283): SimpleNamespace(
            input_packet=json.dumps({"chat_id": 590, "turn_id": 2871}), ticket_id=None, run_id=None,
            error="Pi reported workflow status failed.",
            output_packet=json.dumps({"summary": "Scheduled triage did not run because no Gmail tool was exposed."})),
        (Chat, 590): SimpleNamespace(title="Email action items"),
    }
    @contextmanager
    def session():
        yield SimpleNamespace(get=lambda model, key: rows.get((model, key)))
    monkeypatch.setattr("distr.core.db.get_session", session)
    keys, title, cause = records._run_context(None, 1283)
    assert keys == ["turn:590:2871"] and title == "Email action items"
    assert "no Gmail tool was exposed" in cause
    final = records._telegram_summary(RAW_EMAIL_STOP + "\n" + cause, "failure", title)
    assert "mailbox access was unavailable" in final
    assert_no_internal_text(final)


def test_generic_failure_never_repeats_check_report_boilerplate(transport, monkeypatch):
    manager, drain, _ = transport
    monkeypatch.setattr(records, "_run_context", lambda *a: ([], "Email action items", ""))
    records.record_run_update(execution_session_id=1283, event_type="failed", status="failed",
                              summary="The run failed. Please check the report in Decisions.")
    drain()
    final = manager.send_to_telegram.call_args.kwargs["text"]
    assert "Email action items" in final
    assert_no_internal_text(final)


def test_initial_working_receipt_cannot_confirm_later_failure(monkeypatch):
    from distr.core.workflow import run_control
    from distr.core.initiative import job_progress
    confirm = Mock()
    monkeypatch.setattr(run_control, "record_stop_notice_receipt", confirm)
    monkeypatch.setattr(job_progress, "get_job", lambda key: None)
    seen = {"success"}
    key = "execution:1283"
    metadata = {"keys": [], "kinds": {}, "group": seen}
    monkeypatch.setattr(records, "_NOTICES", {key: seen})
    monkeypatch.setattr(records, "_CARD_CONTEXT", {id(seen): metadata})
    manager, now = Mock(), [100.0]
    batch = records.TelegramRunRecord(manager, clock=lambda: now[0], schedule=lambda *a: None)
    batch.update(key, "Working.")
    metadata["stop_receipt"] = "run-stop:execution:1283:" + "a" * 32
    batch.update(key, "Email action items did not get done because mailbox access was unavailable.")
    batch.receipt(key, 901, chat_id=12345)
    confirm.assert_not_called()  # This ACK only confirms the earlier working message.
    now[0] += 6
    batch.flush(key)
    manager.send_to_telegram.assert_called_once()
    assert manager.edit_telegram_message.call_args.kwargs["interaction_token"] == metadata["stop_receipt"]


def test_final_stop_edit_ack_uses_existing_recipient_validation(monkeypatch):
    from distr.core.integrations.telegram.manager import TelegramWebSocketManager
    from distr.core.workflow import run_control
    confirm = Mock()
    monkeypatch.setattr(run_control, "record_stop_notice_receipt", confirm)
    token = "run-stop:execution:1283:" + "a" * 32
    TelegramWebSocketManager._on_message(SimpleNamespace(_mark_socket_heartbeat_seen=lambda: None), json.dumps({
        "type": "message_edited", "client_message_id": token, "chat_id": 12345, "telegram_message_id": 901,
    }))
    confirm.assert_called_once_with(token, chat_id=12345, message_id=901)


def test_credit_exhaustion_failure_reports_credits_instead_of_access_block():
    for sample in (
        '402: {"message":"This request requires more credits, or fewer max_tokens. code":402}',
        "Error code: 429 - {'error': {'code': 'credit_balance_exhausted', 'message': 'You have no credits remaining.'}}",
    ):
        msg = records._telegram_summary(sample, "failure", "Client issue from Ellouise Meadway")
        assert "ran out of credits" in msg
        assert "access or run problem" not in msg
        assert_no_internal_text(msg)
