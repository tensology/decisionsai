"""End-to-end Google Calendar tests against a stateful in-memory Google Calendar v3 simulator.

Exercises GoogleWorkspaceTool -> GoogleWorkspaceConnector -> simulated Google Calendar API
with real API constraints (IANA timeZone requirement on recurring events, singleEvents vs
orderBy rules, master vs instance ID deletion, text query filtering, batch operations, and
silent-drop prevention).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import unquote

import pytest

from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector
from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool


class FakeGoogleCalendarAPI:
    """In-memory Google Calendar v3 simulator enforcing real API semantics."""

    def __init__(self) -> None:
        self.events: dict[str, dict] = {}
        self.cancelled_instances: set[str] = set()
        self._seq = 0

    def handle(self, method: str, url: str, **kwargs):
        method = method.upper()
        base = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
        assert url.startswith(base), f"Unexpected URL: {url}"
        suffix = url[len(base):].lstrip("/")

        if method == "POST" and not suffix:
            body = dict(kwargs.get("json") or {})
            if body.get("recurrence"):
                start_tz = (body.get("start") or {}).get("timeZone")
                end_tz = (body.get("end") or {}).get("timeZone")
                if not start_tz or not end_tz:
                    raise AssertionError(
                        "Google Calendar API 400: Missing time zone definition for start/end on recurring event"
                    )
            self._seq += 1
            eid = f"evt{self._seq}"
            record = {
                "id": eid,
                "status": "confirmed",
                **body,
            }
            self.events[eid] = record
            return dict(record)

        if method == "GET" and not suffix:
            params = dict(kwargs.get("params") or {})
            single_events = bool(params.get("singleEvents", False))
            if not single_events and params.get("orderBy") == "startTime":
                raise AssertionError(
                    "Google Calendar API 400: orderBy=startTime requires singleEvents=true"
                )
            query = str(params.get("q") or "").strip().lower()
            max_results = int(params.get("maxResults", 250))

            items: list[dict] = []
            for master in self.events.values():
                if query:
                    haystack = " ".join(
                        str(master.get(k) or "") for k in ("summary", "description", "location")
                    ).lower()
                    if query not in haystack:
                        continue
                recurrence = master.get("recurrence") or []
                if single_events and recurrence:
                    # Expand daily/weekly series into 5 occurrences for E2E verification.
                    start_dt = datetime.fromisoformat(master["start"]["dateTime"])
                    end_dt = datetime.fromisoformat(master["end"]["dateTime"])
                    for day_offset in range(5):
                        occ_start = start_dt + timedelta(days=day_offset)
                        occ_end = end_dt + timedelta(days=day_offset)
                        inst_id = f"{master['id']}_{occ_start.strftime('%Y%m%dT%H%M%SZ')}"
                        if inst_id in self.cancelled_instances:
                            continue
                        inst = {
                            **master,
                            "id": inst_id,
                            "recurringEventId": master["id"],
                            "start": {**master["start"], "dateTime": occ_start.isoformat()},
                            "end": {**master["end"], "dateTime": occ_end.isoformat()},
                        }
                        inst.pop("recurrence", None)
                        items.append(inst)
                else:
                    items.append(dict(master))

            return {"items": items[:max_results]}

        event_id = unquote(suffix)

        if method == "GET":
            if event_id in self.events:
                return dict(self.events[event_id])
            return None

        if method == "PATCH":
            if event_id not in self.events:
                return None
            patch = dict(kwargs.get("json") or {})
            existing = dict(self.events[event_id])
            merged = {**existing, **patch}
            if merged.get("recurrence"):
                start_tz = (merged.get("start") or {}).get("timeZone")
                end_tz = (merged.get("end") or {}).get("timeZone")
                if not start_tz or not end_tz:
                    raise AssertionError(
                        "Google Calendar API 400: Missing time zone definition for start/end on recurring patch"
                    )
            self.events[event_id] = merged
            return dict(merged)

        if method == "DELETE":
            if event_id in self.events:
                del self.events[event_id]
                return {}
            if "_" in event_id:
                master_id = event_id.split("_", 1)[0]
                if master_id in self.events:
                    self.cancelled_instances.add(event_id)
                    return {}
            return None

        raise AssertionError(f"Unsupported method/url: {method} {url}")


@pytest.fixture
def calendar_e2e(monkeypatch):
    api = FakeGoogleCalendarAPI()
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    connector.last_error = None
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    monkeypatch.setattr(connector, "is_connected", lambda: True)
    monkeypatch.setattr(connector, "_make_request", api.handle)

    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", connector)
    return tool, api


def test_e2e_single_event_with_native_reminder_avoids_duplicate_nudge_event(calendar_e2e) -> None:
    tool, api = calendar_e2e

    created = tool._run(
        action="create_calendar_event",
        params={
            "summary": "Donkey Kong",
            "start_time": "2026-12-13T16:15:00",
            "end_time": "2026-12-13T16:45:00",
            "reminders": 10,
        },
    )
    assert "ID: evt1" in created
    assert "reminders=popup:10m" in created
    assert len(api.events) == 1

    inspected = tool._run(action="get_calendar_event", params={"event_id": "evt1"})
    assert "Summary: Donkey Kong" in inspected
    assert "Reminders: popup:10m" in inspected

    deleted = tool._run(action="delete_calendar_event", params={"event_id": "evt1"})
    assert "deleted successfully" in deleted
    assert len(api.events) == 0


def test_e2e_daily_recurring_event_create_verify_update_and_delete_series(calendar_e2e) -> None:
    tool, api = calendar_e2e

    # Create daily recurring event without passing explicit time_zone (must auto-attach IANA TZ)
    created = tool._run(
        action="create_calendar_event",
        params={
            "summary": "Shower",
            "start_time": "2026-12-13T13:00:00",
            "end_time": "2026-12-13T13:15:00",
            "recurrence": "daily",
        },
    )
    assert "ID: evt1" in created
    assert "recurrence=RRULE:FREQ=DAILY" in created

    # Inspect master directly
    inspected = tool._run(action="get_calendar_event", params={"event_id": "evt1"})
    assert "Recurrence: RRULE:FREQ=DAILY" in inspected

    # List expanded instances (single_events=True) -> shows 5 occurrences + Recurring Event ID
    expanded = tool._run(action="get_calendar_events", params={"query": "Shower", "max_results": 20})
    assert "Found 5 event(s):" in expanded
    assert "Recurring Event ID: evt1" in expanded

    # List master series (single_events=False) -> shows 1 master event with RRULE
    masters = tool._run(
        action="get_calendar_events",
        params={"query": "Shower", "single_events": False},
    )
    assert "Found 1 event(s):" in masters
    assert "Recurrence: RRULE:FREQ=DAILY" in masters

    # Update recurrence to weekdays
    updated = tool._run(
        action="update_calendar_event",
        params={"event_id": "evt1", "recurrence": "weekdays"},
    )
    assert "recurrence=RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR" in updated

    # Delete a SINGLE instance first -> 4 occurrences remain
    first_inst_id = [
        line.split("Event ID: ", 1)[1]
        for line in expanded.splitlines()
        if line.startswith("Event ID: ")
    ][0]
    del_one = tool._run(action="delete_calendar_event", params={"event_id": first_inst_id})
    assert "Calendar event deleted successfully" in del_one
    after_one = tool._run(action="get_calendar_events", params={"query": "Shower", "max_results": 20})
    assert "Found 4 event(s):" in after_one

    # Now delete the ENTIRE series using an instance ID + delete_series=True -> 0 remain
    second_inst_id = [
        line.split("Event ID: ", 1)[1]
        for line in after_one.splitlines()
        if line.startswith("Event ID: ")
    ][0]
    del_series = tool._run(
        action="delete_calendar_event",
        params={"event_id": second_inst_id, "delete_series": True},
    )
    assert "recurring series deleted successfully" in del_series
    assert len(api.events) == 0


def test_e2e_convert_one_off_to_recurring_without_resending_times(calendar_e2e) -> None:
    tool, api = calendar_e2e

    created = tool._run(
        action="create_calendar_event",
        params={
            "summary": "Shower",
            "start_time": "2026-12-13T13:00:00",
            "end_time": "2026-12-13T13:15:00",
        },
    )
    assert "ID: evt1" in created

    # Convert to recurring without re-specifying start_time/end_time:
    # must succeed because create_calendar_event attached an IANA timeZone.
    updated = tool._run(
        action="update_calendar_event",
        params={"event_id": "evt1", "recurrence": "daily"},
    )
    assert "recurrence=RRULE:FREQ=DAILY" in updated
    assert api.events["evt1"]["recurrence"] == ["RRULE:FREQ=DAILY"]


def test_e2e_query_finds_target_event_in_busy_calendar(calendar_e2e) -> None:
    tool, _api = calendar_e2e

    noise = [
        {
            "summary": f"Protocol D{i:02d} - Wake + jump rope",
            "start_time": f"2026-12-{1 + (i % 25):02d}T07:00:00",
            "end_time": f"2026-12-{1 + (i % 25):02d}T07:15:00",
        }
        for i in range(1, 26)
    ]
    noise.append(
        {
            "summary": "Shower",
            "start_time": "2026-12-13T13:00:00",
            "end_time": "2026-12-13T13:15:00",
            "recurrence": "daily",
        }
    )
    batch_res = tool._run(action="create_calendar_events_batch", events=noise)
    assert "created 26 event(s), failed 0" in batch_res

    found = tool._run(action="get_calendar_events", params={"query": "Shower", "single_events": False})
    assert "Found 1 event(s):" in found
    assert "Summary: Shower" in found
    assert "Recurrence: RRULE:FREQ=DAILY" in found


def test_e2e_batch_delete_and_misrouted_plural_delete(calendar_e2e) -> None:
    tool, api = calendar_e2e

    events = [
        {
            "summary": f"Temp slot {i}",
            "start_time": f"2026-12-14T{9 + i:02d}:00:00",
            "end_time": f"2026-12-14T{9 + i:02d}:30:00",
        }
        for i in range(5)
    ]
    tool._run(action="create_calendar_events_batch", events=events)
    assert len(api.events) == 5

    # Delete first 3 via explicit batch action
    res1 = tool._run(action="delete_calendar_events_batch", event_ids=["evt1", "evt2", "evt3"])
    assert "deleted 3 event(s), failed 0" in res1
    assert len(api.events) == 2

    # Delete remaining 2 via misrouted singular action with plural event_ids
    res2 = tool._run(action="delete_calendar_event", params={"event_ids": ["evt4", "evt5"]})
    assert "deleted 2 event(s), failed 0" in res2
    assert len(api.events) == 0


def test_e2e_action_inference_updates_instead_of_duplicating(calendar_e2e) -> None:
    tool, api = calendar_e2e

    tool._run(
        action="create_calendar_event",
        params={
            "summary": "Standup",
            "start_time": "2026-12-13T09:00:00",
            "end_time": "2026-12-13T09:15:00",
        },
    )
    assert len(api.events) == 1

    # Omit action but include event_id + summary/times -> MUST update evt1, not create evt2
    res = tool._run(
        params={
            "event_id": "evt1",
            "summary": "Daily Standup",
            "start_time": "2026-12-13T09:30:00",
            "end_time": "2026-12-13T09:45:00",
            "recurrence": "weekdays",
        }
    )
    assert "Calendar event updated successfully" in res
    assert len(api.events) == 1
    assert api.events["evt1"]["summary"] == "Daily Standup"
    assert api.events["evt1"]["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"]

    # Omit action with only event_id -> inspects event
    inspected = tool._run(params={"event_id": "evt1"})
    assert "Summary: Daily Standup" in inspected


def test_e2e_unsupported_params_fail_loudly_without_mutating(calendar_e2e) -> None:
    tool, api = calendar_e2e

    res = tool._run(
        action="create_calendar_event",
        params={
            "summary": "Shower",
            "start_time": "2026-12-13T13:00:00",
            "end_time": "2026-12-13T13:15:00",
            "repeat": "daily",
        },
    )
    assert "Unsupported parameter(s)" in res
    assert "repeat" in res
    assert len(api.events) == 0


def test_e2e_schedule_tomorrow_not_truncated_and_includes_event_ids(calendar_e2e) -> None:
    tool, _api = calendar_e2e
    tomorrow = (datetime.now().astimezone() + timedelta(days=1)).strftime("%Y-%m-%d")
    events = [
        {
            "summary": f"Protocol item {i}",
            "start_time": f"{tomorrow}T{6 + (i // 2):02d}:{(i % 2) * 30:02d}:00",
            "end_time": f"{tomorrow}T{6 + (i // 2):02d}:{(i % 2) * 30 + 15:02d}:00",
        }
        for i in range(15)
    ]
    tool._run(action="create_calendar_events_batch", events=events)

    sched = tool._run(action="get_schedule_tomorrow")
    assert "Tomorrow's schedule (15 event(s)):" in sched
    assert "Event ID: evt1" in sched
    assert "Event ID: evt15" in sched
