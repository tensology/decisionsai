"""Written presence notices use the existing chat notice row, with mocked delivery."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core.workflow import run_control


@pytest.mark.parametrize("surface", ["remote", "desktop"])
def test_written_notice_records_row_and_avoids_telegram(surface, monkeypatch):
    from distr.core.chat import ChatService
    send = Mock(side_effect=AssertionError("No real send"))
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
                        lambda: SimpleNamespace(send_to_telegram=send))
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route",
                        lambda **kwargs: SimpleNamespace(surface=surface))
    monkeypatch.setattr(ChatService, "get_current_chat_id", lambda: 41)
    append = Mock(return_value=42)
    monkeypatch.setattr(ChatService, "append_assistant_notice", append)
    notify = Mock(return_value=43)
    monkeypatch.setattr("distr.core.orchestration_events.emit_user_notification", notify)
    result = run_control._route_stop_notice("Ticket INCOMPLETE: stale /Users/fixture/private/test.py",
                                            report={"ticket_id": 44})
    assert result == {"channel": surface, "state": "recorded", "chat_id": 41, "chat_row_id": 42, "failures": []}
    append.assert_called_once_with(41, "Ticket INCOMPLETE: stale [local path]")
    assert notify.call_args.kwargs["payload"]["chat_row_id"] == 42
    send.assert_not_called()


def test_missing_visible_chat_cannot_claim_a_written_notice(monkeypatch):
    from distr.core.chat import ChatService
    monkeypatch.setattr(ChatService, "get_current_chat_id", lambda: None)
    append = Mock(side_effect=AssertionError("Do not create an arbitrary conversation"))
    monkeypatch.setattr(ChatService, "append_assistant_notice", append)
    assert run_control._write_stop_notice("desktop", "INCOMPLETE", {}) is None
    append.assert_not_called()


def test_human_result_note_strips_paths_but_private_context_retains_replay_path():
    from distr.core.kanban.result_packet import format_result_packet_note, summarize_packet_for_step_context
    packet = {"summary": "Checked /Users/fixture/project/check.py", "changes": {"change_summary": []}}
    assert "/Users/fixture" not in format_result_packet_note(packet, title="Result")
    assert "/Users/fixture/project/check.py" in summarize_packet_for_step_context(packet)
