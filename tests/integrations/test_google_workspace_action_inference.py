from __future__ import annotations

import base64
from datetime import datetime
from email import message_from_bytes
from unittest.mock import Mock

from distr.core.agent.tools.integrations.google_workspace_tool import (
    GoogleWorkspaceTool,
    _resolve_google_workspace_action,
)
from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector


def test_resolve_action_from_flattened_calendar_fields() -> None:
    action = _resolve_google_workspace_action(
        None,
        {},
        {
            "summary": "Visit Louis",
            "start_time": "2026-06-20T13:00:00",
            "end_time": "2026-06-20T14:00:00",
        },
    )
    assert action == "create_calendar_event"


def test_resolve_action_from_events_batch() -> None:
    events = [
        {
            "summary": "Breakfast",
            "start_time": "2026-05-05T08:00:00",
            "end_time": "2026-05-05T08:45:00",
        }
    ]
    action = _resolve_google_workspace_action(None, {}, {}, events=events)
    assert action == "create_calendar_events_batch"


def test_recipient_and_body_do_not_imply_sending_or_drafting(monkeypatch):
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    connector = Mock()
    connector.is_connected.return_value = True
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", connector)

    result = tool._run(params={"to": "person@example.org", "body": "A reply."})

    assert "action is required" in result
    connector.send_email.assert_not_called()
    connector.draft_email.assert_not_called()


def test_gmail_reply_draft_uses_original_thread_and_message_headers(monkeypatch):
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    post = Mock(return_value={"id": "draft-1"})
    message = {
        "threadId": "thread-1", "message_id_header": "<original@example.org>",
        "from": "person@example.org", "subject": "Project update",
    }
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    monkeypatch.setattr(connector, "is_connected", lambda: True)
    monkeypatch.setattr(connector, "get_email", Mock(return_value=message))
    monkeypatch.setattr(connector, "_make_request", post)
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", connector)
    params = {"to": "person@example.org", "body": "Thanks.", "message_id": "gmail-1"}

    assert "draft-1" in tool._run(action="draft_email", params=params)
    connector.get_email.assert_called_once_with("gmail-1")
    assert post.call_args.args == ("POST", "https://gmail.googleapis.com/gmail/v1/users/me/drafts")
    draft = post.call_args.kwargs["json"]["message"]
    assert draft["threadId"] == "thread-1"
    raw = message_from_bytes(base64.urlsafe_b64decode(draft["raw"]))
    assert raw["In-Reply-To"] == "<original@example.org>"
    assert raw["Subject"] == "Re: Project update"
    assert raw["To"] == "person@example.org"

    post.reset_mock()
    message["message_id_header"] = ""
    assert "Failed to create draft" in tool._run(action="draft_email", params=params)
    post.assert_not_called()


def test_connection_status_reports_verified_google_authentication(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    fake_connector = type(
        "Conn",
        (),
        {
            "is_connected": lambda self: True,
            "connection_health": lambda self: (True, ""),
        },
    )()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", fake_connector)

    result = tool._run(action="connection_status")

    assert "connected and authentication is healthy" in result


def test_find_and_read_email_uses_targeted_query_and_returns_body(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured = {}

    class Connector:
        last_error = None

        def is_connected(self):
            return True

        def check_inbox(self, max_results=10, query="in:inbox"):
            captured.update(max_results=max_results, query=query)
            return [
                {
                    "id": "wedding-message",
                    "from": "Kaneil",
                    "to": "the owner",
                    "subject": "Wedding itinerary",
                    "date": "2026-10-04",
                    "body": "Padel from noon to two.",
                    "attachments": [],
                }
            ]

    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", Connector())

    result = tool._run(
        action="find_and_read_email",
        params={"query": "Neil wedding"},
    )

    assert captured == {"max_results": 5, "query": "in:inbox Neil wedding"}
    assert "Subject: Wedding itinerary" in result
    assert "Body:\nPadel from noon to two." in result


def test_calendar_lookup_includes_event_id_for_safe_replacement(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)

    class Connector:
        last_error = None

        def is_connected(self):
            return True

        def get_calendar_events(self, *_args):
            return [
                {
                    "id": "existing-event-id",
                    "summary": "Wedding placeholder",
                    "start": {"dateTime": "2026-11-26T12:00:00+02:00"},
                    "end": {"dateTime": "2026-11-27T00:00:00+02:00"},
                }
            ]

    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", Connector())

    result = tool._run(
        action="get_calendar_events",
        params={
            "time_min": "2026-11-26T00:00:00+02:00",
            "time_max": "2026-11-29T00:00:00+02:00",
        },
    )

    assert "Event ID: existing-event-id" in result


def test_list_drafts_clamps_zero_max_results(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured = {}

    class Connector:
        last_error = None

        def is_connected(self):
            return True

        def list_drafts(self, max_results=10):
            captured["max_results"] = max_results
            return []

    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", Connector())

    result = tool._run(action="list_drafts", params={"max_results": 0})

    assert result == "No drafts found."
    assert captured["max_results"] == 10


def test_list_drafts_surfaces_connector_error(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)

    class Connector:
        last_error = "Gmail rejected the request"

        def is_connected(self):
            return True

        def list_drafts(self, max_results=10):
            return []

    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", Connector())

    result = tool._run(action="list_drafts")

    assert result == "Error: Gmail rejected the request"


def test_run_without_action_but_with_calendar_params(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured: dict = {}

    def fake_create_calendar_event(*args, **kwargs):
        captured["summary"] = args[1] if len(args) > 1 else kwargs.get("summary")
        return "evt-1"

    fake_connector = type(
        "Conn",
        (),
        {
            "is_connected": lambda self: True,
            "create_calendar_event": fake_create_calendar_event,
        },
    )()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", fake_connector)

    result = tool._run(
        summary="Visit Louis",
        start_time="2026-06-20T13:00:00",
        end_time="2026-06-20T14:00:00",
    )

    assert result == (
        "Event created successfully (ID: evt-1; "
        "start=2026-06-20T13:00:00; end=2026-06-20T14:00:00)"
    )
    assert captured.get("summary") == "Visit Louis"


def test_calendar_create_surfaces_google_authentication_failure(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    fake_connector = type(
        "Conn",
        (),
        {
            "is_connected": lambda self: True,
            "last_error": (
                "Google authentication failed while refreshing access. "
                "Reconnect the Google account in Settings."
            ),
            "create_calendar_event": lambda *args, **kwargs: None,
        },
    )()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", fake_connector)

    result = tool._run(
        action="create_calendar_event",
        params={
            "summary": "Wine tasting",
            "start_time": "2026-08-08T18:00:00",
            "end_time": "2026-08-08T19:00:00",
        },
    )

    assert result.startswith("Error: Google authentication failed")
    assert "Reconnect the Google account" in result


def test_calendar_event_can_be_deleted_by_returned_id(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured = {}

    def delete_calendar_event(event_id):
        captured["event_id"] = event_id
        return True

    fake_connector = type(
        "Conn",
        (),
        {
            "is_connected": lambda self: True,
            "delete_calendar_event": staticmethod(delete_calendar_event),
        },
    )()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", fake_connector)

    result = tool._run(
        action="delete_calendar_event",
        params={"event_id": "calendar-event-123"},
    )

    assert result == "Calendar event deleted successfully (ID: calendar-event-123)"
    assert captured["event_id"] == "calendar-event-123"


def test_calendar_event_can_be_updated_by_returned_id(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured = {}

    def update_calendar_event(event_id, **kwargs):
        captured.update(event_id=event_id, **kwargs)
        return True

    fake_connector = type(
        "Conn",
        (),
        {
            "is_connected": lambda self: True,
            "update_calendar_event": staticmethod(update_calendar_event),
        },
    )()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", fake_connector)

    result = tool._run(
        action="update_calendar_event",
        params={
            "event_id": "calendar-event-123",
            "start_time": "2026-10-07T12:30:00",
            "end_time": "2026-10-07T14:30:00",
            "time_zone": "Africa/Johannesburg",
        },
    )

    assert result == "Calendar event updated successfully (ID: calendar-event-123)"
    assert captured["event_id"] == "calendar-event-123"
    assert captured["start_time"] == datetime(2026, 10, 7, 12, 30)


def test_create_calendar_event_forwards_and_reports_recurrence_and_reminders(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured = {}

    def fake_create(summary, start_time, end_time, description, location, time_zone, **kwargs):
        captured.update(summary=summary, **kwargs)
        return "rec-evt-1"

    fake_connector = type(
        "Conn",
        (),
        {
            "is_connected": lambda self: True,
            "create_calendar_event": staticmethod(fake_create),
        },
    )()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", fake_connector)

    result = tool._run(
        action="create_calendar_event",
        params={
            "summary": "Shower",
            "start_time": "2026-12-13T13:00:00",
            "end_time": "2026-12-13T13:15:00",
            "recurrence": "daily",
            "reminders": 10,
        },
    )

    assert "ID: rec-evt-1" in result
    assert "recurrence=RRULE:FREQ=DAILY" in result
    assert "reminders=popup:10m" in result
    assert captured["recurrence"] == ["RRULE:FREQ=DAILY"]
    assert captured["reminders"] == {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 10}],
    }


def test_create_calendar_event_rejects_unsupported_params_instead_of_dropping(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    connector = Mock()
    connector.is_connected.return_value = True
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", connector)

    result = tool._run(
        action="create_calendar_event",
        params={
            "summary": "Shower",
            "start_time": "2026-12-13T13:00:00",
            "end_time": "2026-12-13T13:15:00",
            "repeat_forever": True,
        },
    )

    assert "Unsupported parameter(s)" in result
    assert "repeat_forever" in result
    connector.create_calendar_event.assert_not_called()


def test_delete_calendar_events_batch_infers_action_and_deletes_all(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured = {}

    def fake_delete_batch(event_ids):
        captured["event_ids"] = event_ids
        return [
            {"index": i, "event_id": eid, "deleted": True, "error": None}
            for i, eid in enumerate(event_ids)
        ]

    fake_connector = type(
        "Conn",
        (),
        {
            "is_connected": lambda self: True,
            "delete_calendar_events_batch": staticmethod(fake_delete_batch),
        },
    )()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", fake_connector)

    result = tool._run(event_ids=["evt-1", "evt-2", "evt-3"])

    assert captured["event_ids"] == ["evt-1", "evt-2", "evt-3"]
    assert "deleted 3 event(s), failed 0" in result


def test_get_calendar_events_surfaces_recurrence_and_recurring_event_id(monkeypatch) -> None:
    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    captured = {}

    class Connector:
        last_error = None

        def is_connected(self):
            return True

        def get_calendar_events(self, time_min, time_max, max_results, single_events=True):
            captured["single_events"] = single_events
            return [
                {
                    "id": "master-1",
                    "summary": "Shower",
                    "start": {"dateTime": "2026-12-13T13:00:00+02:00"},
                    "end": {"dateTime": "2026-12-13T13:15:00+02:00"},
                    "recurrence": ["RRULE:FREQ=DAILY"],
                    "recurringEventId": "master-1",
                    "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]},
                }
            ]

    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", Connector())

    result = tool._run(
        action="get_calendar_events",
        params={"single_events": False},
    )

    assert captured["single_events"] is False
    assert "Recurrence: RRULE:FREQ=DAILY" in result
    assert "Recurring Event ID: master-1" in result
    assert "Reminders: popup:10m" in result
