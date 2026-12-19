from datetime import datetime, timedelta, timezone

from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector


def _connector(monkeypatch):
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    captured = {}
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)

    def request(method, url, **kwargs):
        captured.update(method=method, url=url, kwargs=kwargs)
        return {"id": "evt-1"}

    monkeypatch.setattr(connector, "_make_request", request)
    return connector, captured


def test_create_calendar_event_keeps_requested_local_wall_time(monkeypatch) -> None:
    connector, captured = _connector(monkeypatch)

    event_id = connector.create_calendar_event(
        "Meeting",
        datetime(2026, 10, 7, 12, 30),
        datetime(2026, 10, 7, 14, 30),
        time_zone="Africa/Johannesburg",
    )

    event = captured["kwargs"]["json"]
    assert event_id == "evt-1"
    assert event["start"] == {
        "dateTime": "2026-10-07T12:30:00+02:00",
        "timeZone": "Africa/Johannesburg",
    }
    assert event["end"]["dateTime"] == "2026-10-07T14:30:00+02:00"


def test_calendar_query_converts_offset_to_real_utc(monkeypatch) -> None:
    connector, captured = _connector(monkeypatch)
    start = datetime(2026, 10, 7, 12, 30, tzinfo=timezone(timedelta(hours=2)))

    connector.get_calendar_events(start, start + timedelta(hours=2))

    params = captured["kwargs"]["params"]
    assert params["timeMin"] == "2026-10-07T10:30:00Z"
    assert params["timeMax"] == "2026-10-07T12:30:00Z"


def test_update_calendar_event_patches_existing_event(monkeypatch) -> None:
    connector, captured = _connector(monkeypatch)

    updated = connector.update_calendar_event(
        "evt-1",
        start_time=datetime(2026, 10, 7, 12, 30),
        end_time=datetime(2026, 10, 7, 14, 30),
        time_zone="Africa/Johannesburg",
    )

    assert updated
    assert captured["method"] == "PATCH"
    assert captured["url"].endswith("/evt-1")
    assert captured["kwargs"]["json"]["start"]["dateTime"].endswith("+02:00")


def test_create_calendar_event_with_recurrence_and_reminders_sets_iana_timezone(monkeypatch) -> None:
    connector, captured = _connector(monkeypatch)

    event_id = connector.create_calendar_event(
        "Shower",
        datetime(2026, 12, 13, 13, 0),
        datetime(2026, 12, 13, 13, 15),
        recurrence="daily",
        reminders=10,
    )

    event = captured["kwargs"]["json"]
    assert event_id == "evt-1"
    assert event["recurrence"] == ["RRULE:FREQ=DAILY"]
    assert event["reminders"] == {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 10}],
    }
    assert event["start"].get("timeZone")
    assert event["end"].get("timeZone") == event["start"]["timeZone"]


def test_create_calendar_event_rejects_invalid_recurrence(monkeypatch) -> None:
    import pytest

    connector, _captured = _connector(monkeypatch)
    with pytest.raises(ValueError, match="Invalid recurrence rule"):
        connector.create_calendar_event(
            "Bad rule",
            datetime(2026, 12, 13, 13, 0),
            datetime(2026, 12, 13, 13, 15),
            recurrence="every banana",
        )


def test_update_calendar_event_patches_recurrence_and_clear(monkeypatch) -> None:
    connector, captured = _connector(monkeypatch)

    updated = connector.update_calendar_event(
        "evt-1",
        recurrence="FREQ=WEEKLY;BYDAY=MO,WE,FR",
        reminders=[{"method": "popup", "minutes": 15}],
    )
    assert updated
    assert captured["kwargs"]["json"]["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR"]
    assert captured["kwargs"]["json"]["reminders"] == {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 15}],
    }

    cleared = connector.update_calendar_event("evt-1", recurrence=[])
    assert cleared
    assert captured["kwargs"]["json"] == {"recurrence": []}


def test_delete_calendar_events_batch_deletes_multiple_ids(monkeypatch) -> None:
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    deleted_ids = []
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)

    def fake_delete(event_id):
        deleted_ids.append(event_id)
        return event_id != "bad-id"

    monkeypatch.setattr(connector, "delete_calendar_event", fake_delete)
    rows = connector.delete_calendar_events_batch(["evt-1", "bad-id", "evt-2"])
    assert deleted_ids == ["evt-1", "bad-id", "evt-2"]
    assert [r["deleted"] for r in rows] == [True, False, True]


def test_get_calendar_events_single_events_false_omits_order_by(monkeypatch) -> None:
    connector, captured = _connector(monkeypatch)
    connector.get_calendar_events(single_events=False)
    params = captured["kwargs"]["params"]
    assert params["singleEvents"] is False
    assert "orderBy" not in params


def test_get_calendar_events_paginates_and_filters_summary(monkeypatch) -> None:
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    seen_tokens = []

    pages = {
        None: {
            "items": [
                {"id": "p1", "summary": "Protocol D01 - Wake", "start": {"dateTime": "2026-12-01T07:00:00+02:00"}},
                {"id": "o1", "summary": "Dentist", "start": {"dateTime": "2026-12-01T10:00:00+02:00"}},
            ],
            "nextPageToken": "tok-2",
        },
        "tok-2": {
            "items": [
                {"id": "p2", "summary": "Protocol D02 - Walk", "start": {"dateTime": "2026-12-02T07:00:00+02:00"}},
                {"id": "o2", "summary": "Review protocol notes", "start": {"dateTime": "2026-12-02T12:00:00+02:00"}},
            ],
        },
    }

    def fake_request(method, url, **kwargs):
        token = kwargs.get("params", {}).get("pageToken")
        seen_tokens.append(token)
        return pages[token]

    monkeypatch.setattr(connector, "_make_request", fake_request)

    events = connector.get_calendar_events(max_results=50, query="Protocol", summary_prefix="Protocol ")
    assert seen_tokens == [None, "tok-2"]
    assert [e["id"] for e in events] == ["p1", "p2"]


def test_delete_calendar_events_matching_rejects_empty_or_wildcard_filter(monkeypatch) -> None:
    import pytest

    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)

    with pytest.raises(ValueError, match="At least one specific filter"):
        connector.delete_calendar_events_matching()

    with pytest.raises(ValueError, match="At least one specific filter"):
        connector.delete_calendar_events_matching(query="*")

    with pytest.raises(ValueError, match="At least one specific filter"):
        connector.delete_calendar_events_matching(summary_contains="a")


def test_delete_calendar_events_matching_dry_run_and_execute(monkeypatch) -> None:
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    deleted_ids = []

    sample_events = [
        {"id": "evt-1", "summary": "Protocol D01 - Wake", "start": {"dateTime": "2026-12-01T07:00:00+02:00"}},
        {"id": "evt-2", "summary": "Protocol D02 - Wake", "start": {"dateTime": "2026-12-02T07:00:00+02:00"}},
        {"id": "evt-3", "summary": "Protocol D03 - Wake", "start": {"dateTime": "2026-12-03T07:00:00+02:00"}},
    ]

    monkeypatch.setattr(connector, "get_calendar_events", lambda *a, **kw: list(sample_events))
    monkeypatch.setattr(connector, "delete_calendar_event", lambda eid, **kw: (deleted_ids.append(eid) or True))

    preview = connector.delete_calendar_events_matching(summary_prefix="Protocol", dry_run=True)
    assert preview["dry_run"] is True
    assert preview["matched"] == 3
    assert preview["deleted"] == 0
    assert preview["first_start"] == "2026-12-01T07:00:00+02:00"
    assert preview["last_start"] == "2026-12-03T07:00:00+02:00"
    assert deleted_ids == []

    outcome = connector.delete_calendar_events_matching(summary_prefix="Protocol", dry_run=False)
    assert outcome["dry_run"] is False
    assert outcome["deleted"] == 3
    assert outcome["failed"] == 0
    assert deleted_ids == ["evt-1", "evt-2", "evt-3"]


def test_delete_calendar_events_matching_deduplicates_recurring_series(monkeypatch) -> None:
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    deleted_calls = []

    sample_events = [
        {"id": "master1_20261201T050000Z", "recurringEventId": "master1", "summary": "Protocol D01", "start": {"dateTime": "2026-12-01T07:00:00+02:00"}},
        {"id": "master1_20261202T050000Z", "recurringEventId": "master1", "summary": "Protocol D01", "start": {"dateTime": "2026-12-02T07:00:00+02:00"}},
        {"id": "single1", "summary": "Protocol D03", "start": {"dateTime": "2026-12-03T07:00:00+02:00"}},
    ]

    monkeypatch.setattr(connector, "get_calendar_events", lambda *a, **kw: list(sample_events))
    monkeypatch.setattr(
        connector,
        "delete_calendar_event",
        lambda eid, delete_series=False: (deleted_calls.append((eid, delete_series)) or True),
    )

    outcome = connector.delete_calendar_events_matching(
        summary_prefix="Protocol",
        delete_series=True,
        dry_run=False,
    )
    assert outcome["matched"] == 3
    assert outcome["target_count"] == 2
    assert outcome["deleted"] == 2
    assert deleted_calls == [("master1", True), ("single1", True)]


def test_tool_get_calendar_events_auto_compacts_large_list_and_matching_delete(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool()
    fake_connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    monkeypatch.setattr(fake_connector, "is_connected", lambda: True)
    object.__setattr__(tool, "connector", fake_connector)
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)

    many_events = [
        {
            "id": f"evt-{i:03d}",
            "summary": f"Protocol D{i:02d} - Step",
            "start": {"dateTime": f"2026-12-{(i % 28) + 1:02d}T07:00:00+02:00"},
            "end": {"dateTime": f"2026-12-{(i % 28) + 1:02d}T07:15:00+02:00"},
            "description": "Long description " * 20,
        }
        for i in range(80)
    ]
    monkeypatch.setattr(fake_connector, "get_calendar_events", lambda *a, **kw: list(many_events))

    out = tool._run(action="get_calendar_events", params={"max_results": 250})
    assert "Found 80 event(s)" in out
    assert "45 more events omitted" in out
    assert "delete_calendar_events_matching" in out
    assert len(out) < 5000

    monkeypatch.setattr(
        fake_connector,
        "delete_calendar_events_matching",
        lambda **kw: {
            "dry_run": kw.get("dry_run", False),
            "matched": 80,
            "target_count": 80,
            "deleted": 0 if kw.get("dry_run") else 80,
            "failed": 0,
            "has_more": False,
            "first_start": "2026-12-01T07:00:00+02:00",
            "last_start": "2026-12-28T07:00:00+02:00",
            "samples": [{"id": "evt-000", "summary": "Protocol D00 - Step", "start": "2026-12-01T07:00:00+02:00"}],
            "errors": [],
        },
    )

    dry_out = tool._run(
        action="delete_calendar_events_matching",
        params={"summary_prefix": "Protocol", "dry_run": True},
    )
    assert "Dry run: matched 80 calendar event(s)" in dry_out

    del_out = tool._run(
        action="delete_calendar_events_matching",
        params={"summary_prefix": "Protocol", "dry_run": False},
    )
    assert "Deleted 80 of 80 matching calendar event(s)" in del_out


def test_delete_calendar_events_matching_retries_on_rate_limit(monkeypatch) -> None:
    import time as _time

    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    monkeypatch.setattr(_time, "sleep", lambda _s: None)

    sample_events = [
        {"id": "evt-rl", "summary": "Protocol D01", "start": {"dateTime": "2026-12-07T07:00:00+02:00"}},
    ]
    monkeypatch.setattr(connector, "get_calendar_events", lambda *a, **kw: list(sample_events))

    attempts = {"count": 0}

    def flaky_delete(eid, **kw):
        attempts["count"] += 1
        if attempts["count"] < 3:
            connector.last_error = "API request failed: 403 Client Error: Forbidden (rateLimitExceeded)"
            return False
        connector.last_error = None
        return True

    monkeypatch.setattr(connector, "delete_calendar_event", flaky_delete)

    outcome = connector.delete_calendar_events_matching(summary_prefix="Protocol", dry_run=False)
    assert attempts["count"] == 3
    assert outcome["deleted"] == 1
    assert outcome["failed"] == 0
