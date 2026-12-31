"""Property & stateful tests for Multi-Event Working Entity Ledger and Batch Calendar Updates.

Exact regression suite for chats 7263-7267 where creating 3 Google Calendar events
and asking 56 seconds later to "move them one day back at 4pm" failed due to:
  1. Cross-turn entity amnesia (created event_ids dropped from context).
  2. Missing update_calendar_events_batch (only 1 of 3 moved, falsely reported Done).
  3. Bad action name bounce (list_calendar_events / move_calendar_events -> Unknown action).
  4. Provider drift (querying local Decisions calendar instead of Google Calendar).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from distr.core.agent.services.llm.context_selection import select_messages_for_context
from distr.core.agent.tools.integrations.google_workspace_tool import (
    GoogleWorkspaceTool,
    normalize_google_workspace_action_name,
)
from distr.core.agent.working_entity_ledger import (
    LEDGER_CONTEXT_PREFIX,
    build_pinned_ledger_message,
    clear_ledger,
    format_pinned_entity_context,
    get_latest_batch,
    get_recent_entities,
    record_entities,
    reset_active_ledger_chat_id,
    set_active_ledger_chat_id,
    verify_batch_coverage,
)


class _FakeGoogleCalendarConnector:
    """In-memory Google Calendar connector for deterministic property testing."""

    def __init__(self, *, fail_ids: set[str] | None = None) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.fail_ids: set[str] = set(fail_ids or ())
        self.last_error: str = ""
        self._seq = 0

    def is_connected(self) -> bool:
        return True

    def create_calendar_event(
        self,
        summary: str,
        start_time: datetime,
        end_time: datetime,
        description: str | None = None,
        location: str | None = None,
        time_zone: str | None = None,
        recurrence: Any = None,
        reminders: Any = None,
    ) -> str:
        self._seq += 1
        eid = f"gcal_{self._seq}"
        self.events[eid] = {
            "id": eid,
            "summary": summary,
            "start_time": start_time,
            "end_time": end_time,
            "description": description,
            "location": location,
        }
        return eid

    def create_calendar_events_batch(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for pos, ev in enumerate(events):
            idx = ev.get("_batch_index", pos)
            eid = self.create_calendar_event(
                ev["summary"],
                ev["start_time"],
                ev["end_time"],
                ev.get("description"),
                ev.get("location"),
                ev.get("time_zone"),
            )
            rows.append({"index": idx, "summary": ev["summary"], "event_id": eid, "error": None})
        return rows

    def update_calendar_event(
        self,
        event_id: str,
        *,
        summary: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        description: str | None = None,
        location: str | None = None,
        time_zone: str | None = None,
        recurrence: Any = None,
        reminders: Any = None,
    ) -> bool:
        if event_id in self.fail_ids or event_id not in self.events:
            self.last_error = f"event {event_id} rejected"
            return False
        rec = self.events[event_id]
        if summary is not None:
            rec["summary"] = summary
        if start_time is not None:
            rec["start_time"] = start_time
        if end_time is not None:
            rec["end_time"] = end_time
        return True

    def update_calendar_events_batch(self, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for pos, item in enumerate(updates):
            idx = item.get("_batch_index", pos)
            eid = str(item.get("event_id") or "")
            ok = self.update_calendar_event(
                eid,
                summary=item.get("summary"),
                start_time=item.get("start_time"),
                end_time=item.get("end_time"),
            )
            rows.append(
                {
                    "index": idx,
                    "event_id": eid,
                    "summary": item.get("summary"),
                    "updated": ok,
                    "error": None if ok else self.last_error,
                }
            )
        return rows

    def get_calendar_events(self, **_kwargs) -> list[dict[str, Any]]:
        return list(self.events.values())


def _make_tool(connector: _FakeGoogleCalendarConnector) -> GoogleWorkspaceTool:
    tool = GoogleWorkspaceTool()
    object.__setattr__(tool, "connector", connector)
    object.__setattr__(tool, "_connector", connector)
    object.__setattr__(tool, "_initialized", True)
    object.__setattr__(tool, "_lazy_initialized", True)
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    return tool


# ---------------------------------------------------------------------------
# Property 1: Zero cross-turn amnesia under tight token budgets
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=35, deadline=None)
@given(
    n_events=st.integers(min_value=1, max_value=12),
    prior_turns=st.integers(min_value=0, max_value=10),
    max_tokens=st.integers(min_value=900, max_value=6000),
)
def test_property_working_entity_ledger_never_evicted_across_turns(
    n_events: int,
    prior_turns: int,
    max_tokens: int,
):
    chat_id = 9001
    clear_ledger(chat_id)
    base = datetime(2027, 1, 4, 9, 0, 0)
    items = [
        {
            "event_id": f"evt_{i}",
            "summary": f"Delivery step {i}",
            "start_time": (base + timedelta(days=i)).isoformat(),
            "end_time": (base + timedelta(days=i, minutes=30)).isoformat(),
        }
        for i in range(n_events)
    ]
    record_entities(chat_id, provider="google_calendar", entity_type="calendar_event", items=items)

    ledger_msg = build_pinned_ledger_message(chat_id)
    assert ledger_msg is not None
    assert LEDGER_CONTEXT_PREFIX in ledger_msg["content"]
    assert "google_calendar" in ledger_msg["content"]

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You are Hayley."},
        ledger_msg,
    ]
    for t in range(prior_turns):
        messages.append({"role": "user", "content": f"Older chatter {t} " + ("x" * 300)})
        messages.append({"role": "assistant", "content": f"Older reply {t} " + ("y" * 300)})
    messages.append({"role": "user", "content": "Move them one day back and set them to 4pm"})

    selected = select_messages_for_context(messages, max_tokens=max_tokens, reserve_tokens=256)
    combined = "\n".join(str(m.get("content") or "") for m in selected)
    for i in range(n_events):
        assert f"evt_{i}" in combined
    assert "google_calendar" in combined
    assert "Move them one day back" in combined
    clear_ledger(chat_id)


# ---------------------------------------------------------------------------
# Property 2: Batch update parity & honest partial-failure reporting
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=35, deadline=None)
@given(
    n_events=st.integers(min_value=2, max_value=10),
    fail_count=st.integers(min_value=0, max_value=4),
)
def test_property_batch_update_honest_coverage(n_events: int, fail_count: int):
    chat_id = 9002
    clear_ledger(chat_id)
    fail_count = min(fail_count, n_events)
    fail_ids = {f"gcal_{i + 1}" for i in range(fail_count)}
    conn = _FakeGoogleCalendarConnector(fail_ids=fail_ids)
    tool = _make_tool(conn)

    base = datetime(2027, 1, 4, 9, 0, 0)
    create_payload = [
        {
            "summary": f"Order event {i}",
            "start_time": (base + timedelta(days=i)).isoformat(),
            "end_time": (base + timedelta(days=i, minutes=30)).isoformat(),
        }
        for i in range(n_events)
    ]
    tok = set_active_ledger_chat_id(chat_id)
    try:
        out_create = tool._run(action="create_calendar_events_batch", events=create_payload)
        assert f"created {n_events} event(s)" in out_create

        batch = get_latest_batch(chat_id, provider="google_calendar")
        assert len(batch) == n_events

        updates = [
            {
                "event_id": item["entity_id"],
                "start_time": (datetime.fromisoformat(item["start_time"]) - timedelta(days=1)).replace(hour=16, minute=0).isoformat(),
                "end_time": (datetime.fromisoformat(item["start_time"]) - timedelta(days=1)).replace(hour=16, minute=30).isoformat(),
            }
            for item in batch
        ]
        out_update = tool._run(action="update_calendar_events_batch", updates=updates)

        if fail_count == 0:
            assert f"updated {n_events} of {n_events} event(s)" in out_update
            assert "PARTIAL BATCH UPDATE" not in out_update
            for item in batch:
                assert conn.events[item["entity_id"]]["start_time"].hour == 16
        else:
            assert "PARTIAL BATCH UPDATE" in out_update
            assert f"updated {n_events - fail_count} of {n_events}" in out_update
            for fid in fail_ids:
                assert fid in out_update
    finally:
        reset_active_ledger_chat_id(tok)
        clear_ledger(chat_id)


# ---------------------------------------------------------------------------
# Property 3: Calendar action aliases never bounce with Unknown action
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=30, deadline=None)
@given(
    alias=st.sampled_from([
        "list_calendar_events",
        "list_events",
        "search_calendar_events",
        "move_calendar_event",
        "reschedule_calendar_event",
        "move_calendar_events",
        "update_calendar_events",
        "batch_update_calendar_events",
        "reschedule_calendar_events_batch",
    ])
)
def test_property_calendar_action_aliases_normalize_cleanly(alias: str):
    normalized = normalize_google_workspace_action_name(alias)
    assert normalized in {
        "get_calendar_events",
        "update_calendar_event",
        "update_calendar_events_batch",
    }


# ---------------------------------------------------------------------------
# Exact Regression Replay: Chats 7263-7267
# ---------------------------------------------------------------------------

def test_regression_chats_7263_to_7267_three_delivery_events_shifted_together():
    chat_id = 6745
    clear_ledger(chat_id)
    conn = _FakeGoogleCalendarConnector()
    # Pre-existing unrelated event on Jan 4 ("Snuza is Back") that must NOT be touched.
    conn.create_calendar_event(
        "Snuza is Back",
        datetime(2027, 1, 4, 0, 0, 0),
        datetime(2027, 1, 4, 23, 59, 0),
    )
    tool = _make_tool(conn)

    tok = set_active_ledger_chat_id(chat_id)
    try:
        # Turn 7263: create 3 delivery/collection events in Google Calendar.
        res_create = tool._run(
            action="create_calendar_events_batch",
            events=[
                {"summary": "Estimated collection from store (1)", "start_time": "2027-01-03T09:00:00", "end_time": "2027-01-03T09:30:00"},
                {"summary": "Delivery by: order arriving", "start_time": "2027-01-04T09:00:00", "end_time": "2027-01-04T09:30:00"},
                {"summary": "Estimated collection from store (2)", "start_time": "2027-01-09T09:00:00", "end_time": "2027-01-09T09:30:00"},
            ],
        )
        assert "created 3 event(s)" in res_create

        # Turn 7264: Working Entity Ledger carries exact 3 event_ids + google_calendar provider.
        pinned = format_pinned_entity_context(chat_id)
        assert "Active provider: google_calendar" in pinned
        assert "latest batch has 3 item(s)" in pinned
        assert "Snuza is Back" not in pinned

        batch = get_latest_batch(chat_id, provider="google_calendar")
        assert len(batch) == 3

        # Turn 7264/7266: Move all 3 one day back at 16:00 using alias `move_calendar_events`.
        updates = []
        for item in batch:
            orig_start = datetime.fromisoformat(item["start_time"])
            new_start = (orig_start - timedelta(days=1)).replace(hour=16, minute=0, second=0)
            new_end = new_start + timedelta(minutes=30)
            updates.append(
                {
                    "event_id": item["entity_id"],
                    "start_time": new_start.isoformat(),
                    "end_time": new_end.isoformat(),
                }
            )

        res_move = tool._run(action="move_calendar_events", updates=updates)
        assert "updated 3 of 3 event(s)" in res_move
        assert "Error: Unknown action" not in res_move

        # Verify all 3 shifted 1 day earlier to 16:00, and Snuza is Back remained untouched.
        assert conn.events["gcal_1"]["summary"] == "Snuza is Back"
        assert conn.events["gcal_1"]["start_time"] == datetime(2027, 1, 4, 0, 0, 0)
        assert conn.events["gcal_2"]["start_time"] == datetime(2027, 1, 2, 16, 0, 0)
        assert conn.events["gcal_3"]["start_time"] == datetime(2027, 1, 3, 16, 0, 0)
        assert conn.events["gcal_4"]["start_time"] == datetime(2027, 1, 8, 16, 0, 0)
    finally:
        reset_active_ledger_chat_id(tok)
        clear_ledger(chat_id)


# ---------------------------------------------------------------------------
# Stateful Machine: Fuzz create/update/partial-fail/context-selection sequences
# ---------------------------------------------------------------------------

class MultiEventLedgerMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.chat_id = 9199
        clear_ledger(self.chat_id)
        self.conn = _FakeGoogleCalendarConnector()
        self.tool = _make_tool(self.conn)
        self.known_ids: list[str] = []

    @rule(count=st.integers(min_value=1, max_value=5))
    def create_batch(self, count: int) -> None:
        base = datetime(2027, 2, 1, 9, 0, 0)
        payload = [
            {
                "summary": f"Item {len(self.known_ids) + i}",
                "start_time": (base + timedelta(days=i)).isoformat(),
                "end_time": (base + timedelta(days=i, minutes=30)).isoformat(),
            }
            for i in range(count)
        ]
        tok = set_active_ledger_chat_id(self.chat_id)
        try:
            out = self.tool._run(action="create_calendar_events_batch", events=payload)
            assert f"created {count} event(s)" in out
        finally:
            reset_active_ledger_chat_id(tok)
        batch = get_latest_batch(self.chat_id, provider="google_calendar")
        assert len(batch) == count
        self.known_ids.extend(item["entity_id"] for item in batch)

    @rule(shift_hours=st.integers(min_value=1, max_value=6))
    def update_latest_batch(self, shift_hours: int) -> None:
        batch = get_latest_batch(self.chat_id, provider="google_calendar")
        if not batch:
            return
        updates = []
        for item in batch:
            st_dt = datetime.fromisoformat(item["start_time"]) + timedelta(hours=shift_hours)
            updates.append(
                {
                    "event_id": item["entity_id"],
                    "start_time": st_dt.isoformat(),
                    "end_time": (st_dt + timedelta(minutes=30)).isoformat(),
                }
            )
        tok = set_active_ledger_chat_id(self.chat_id)
        try:
            out = self.tool._run(action="update_calendar_events_batch", updates=updates)
            assert f"updated {len(batch)} of {len(batch)} event(s)" in out
        finally:
            reset_active_ledger_chat_id(tok)

    @invariant()
    def ledger_stays_bounded_and_consistent(self) -> None:
        recent = get_recent_entities(self.chat_id, provider="google_calendar", limit=50)
        assert len(recent) <= 30
        for row in recent:
            assert row["entity_id"] in self.conn.events
        if recent:
            cov = verify_batch_coverage(
                [r["entity_id"] for r in recent],
                [r["entity_id"] for r in recent],
            )
            assert cov["complete"] is True

    def teardown(self) -> None:
        clear_ledger(self.chat_id)


TestMultiEventLedgerMachine = MultiEventLedgerMachine.TestCase


def test_ledger_scopes_identities_by_account_and_container_and_preserves_large_active_batch():
    chat_id = 9101
    clear_ledger(chat_id)
    try:
        # Same entity_id in two different accounts/calendars must not collide.
        record_entities(
            chat_id,
            provider="google_calendar",
            account="work@example.com",
            container="primary",
            entity_type="calendar_event",
            items=[{"event_id": "shared_1", "summary": "Work standup"}],
            batch_id="b-work",
        )
        record_entities(
            chat_id,
            provider="google_calendar",
            account="personal@example.com",
            container="family",
            entity_type="calendar_event",
            items=[{"event_id": "shared_1", "summary": "Family dinner"}],
            batch_id="b-personal",
        )
        work_batch = get_latest_batch(chat_id, provider="google_calendar", account="work@example.com", container="primary")
        personal_batch = get_latest_batch(chat_id, provider="google_calendar", account="personal@example.com", container="family")
        assert len(work_batch) == 1 and work_batch[0]["summary"] == "Work standup"
        assert len(personal_batch) == 1 and personal_batch[0]["summary"] == "Family dinner"

        # Active batch larger than MAX_ENTITIES_PER_CHAT (30) is never silently truncated.
        big_items = [{"event_id": f"big_{i}", "summary": f"Item {i}"} for i in range(35)]
        record_entities(
            chat_id,
            provider="google_calendar",
            account="work@example.com",
            container="primary",
            entity_type="calendar_event",
            items=big_items,
            batch_id="b-big",
        )
        persisted_big = get_latest_batch(chat_id, provider="google_calendar", account="work@example.com", container="primary")
        assert len(persisted_big) == 35
        ctx = format_pinned_entity_context(chat_id, limit=10)
        assert "Showing 10 of 35 items in batch b-big" in ctx
    finally:
        clear_ledger(chat_id)


def test_batch_update_reports_unknown_timeout_outcomes_separately_from_failures():
    conn = _FakeGoogleCalendarConnector()
    base = datetime(2027, 2, 10, 10, 0, 0)
    e1 = conn.create_calendar_event("One", base, base + timedelta(minutes=30))
    e2 = conn.create_calendar_event("Two", base + timedelta(days=1), base + timedelta(days=1, minutes=30))
    e3 = conn.create_calendar_event("Three", base + timedelta(days=2), base + timedelta(days=2, minutes=30))

    def _batch_with_timeout(updates):
        return [
            {"index": 0, "event_id": e1, "summary": "One", "updated": True, "error": None},
            {"index": 1, "event_id": e2, "summary": "Two", "updated": False, "unknown": True, "error": "request timeout after 30s"},
            {"index": 2, "event_id": e3, "summary": "Three", "updated": False, "error": "403 forbidden"},
        ]

    conn.update_calendar_events_batch = _batch_with_timeout
    tool = _make_tool(conn)
    out = tool._run(
        action="update_calendar_events_batch",
        updates=[
            {"event_id": e1, "start_time": (base + timedelta(hours=1)).isoformat(), "end_time": (base + timedelta(hours=2)).isoformat()},
            {"event_id": e2, "start_time": (base + timedelta(days=1, hours=1)).isoformat(), "end_time": (base + timedelta(days=1, hours=2)).isoformat()},
            {"event_id": e3, "start_time": (base + timedelta(days=2, hours=1)).isoformat(), "end_time": (base + timedelta(days=2, hours=2)).isoformat()},
        ],
    )
    assert "PARTIAL BATCH UPDATE: updated 1 of 3 event(s)" in out
    assert f"UNKNOWN id={e2} (reconcile before retry)" in out
    assert f"FAILED id={e3}" in out

    cov = verify_batch_coverage([e1, e2, e3], [e1], [e3], [e2])
    assert cov["complete"] is False
    assert cov["status"] == "partial"
    assert cov["requested"] == 3
    assert cov["confirmed"] == 1
    assert cov["failed_ids"] == [e3]
    assert cov["unknown_ids"] == [e2]
    assert cov["missing_ids"] == []

