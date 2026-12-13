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
