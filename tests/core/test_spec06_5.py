import json
import time
import pytest
from types import SimpleNamespace
from distr.core.agent.side_effect_confirmation import confirmation_block_reason


def owner(*texts):
    return SimpleNamespace(_messages=[{"role": "user", "content": text} for text in texts])


def test_go_ahead_two_messages_back():
    subject = owner("Ticket 701", "yes do it", "Keep it small", "Any progress?")
    subject._pending_side_effect_confirmation = {"tool": "spawn_ticket_workflow", "arguments": json.dumps({"ticket_id": 701}, sort_keys=True), "at": time.time()}
    assert confirmation_block_reason(subject, "spawn_ticket_workflow", {"ticket_id": 701}, "Any progress?") == ""


def test_hold_revokes_go_ahead():
    subject = owner("Implement ticket 701", "go", "hold", "Any progress?")
    assert confirmation_block_reason(subject, "spawn_ticket_workflow", {"ticket_id": 701}, "Any progress?")


def test_other_ticket_not_authorized():
    subject = owner("Implement ticket 702", "approved", "Any progress?")
    assert confirmation_block_reason(subject, "spawn_ticket_workflow", {"ticket_id": 701}, "Any progress?")


def test_pending_confirmation_bound_to_action():
    subject = owner("Any progress?")
    assert confirmation_block_reason(subject, "spawn_ticket_workflow", {"ticket_id": 701}, "Any progress?")
    assert confirmation_block_reason(subject, "spawn_ticket_workflow", {"ticket_id": 702}, "yes do it")


@pytest.mark.parametrize("tool", ["google_workspace", "tensology_workspace", "whatsapp", "telegram", "slack"])
def test_old_send_verb_does_not_authorize_send_now(tool):
    subject = owner("Send the update", "Keep it short", "Any progress?")
    assert confirmation_block_reason(subject, tool, {"action": "send_message"}, "Any progress?")


def test_send_requires_latest_request_or_matching_pending_confirmation():
    subject = owner()
    args = {"action": "send_email", "recipient": "example@example.invalid"}
    assert confirmation_block_reason(subject, "google_workspace", args, "Send the update") == ""
    assert confirmation_block_reason(subject, "google_workspace", args, "Draft the update")
    assert confirmation_block_reason(subject, "google_workspace", {**args, "recipient": "other@example.invalid"}, "yes")
    assert confirmation_block_reason(subject, "google_workspace", args, "yes")
    assert confirmation_block_reason(subject, "google_workspace", args, "yes") == ""


def test_recorded_playback_does_not_inherit_history_authorization():
    subject = owner("Play the action", "Any progress?")
    assert confirmation_block_reason(subject, "play_action", {}, "Any progress?")
