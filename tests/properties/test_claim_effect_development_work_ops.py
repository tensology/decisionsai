"""work_ops must not report stale running tickets as live work."""
from __future__ import annotations

import time

from distr.core.kanban.work_ops import reconcile_work_status_item


def test_stale_running_ticket_is_hidden_from_the_default_in_flight_view():
    now = time.time()
    stale = now - 3 * 24 * 3600
    item = reconcile_work_status_item(
        {"ticket_id": 580, "status": "executing", "created_at": stale, "updated_at": now},
        {
            "id": 580,
            "title": "Load latest RelightSA DB",
            "workflow_status": "running",
            "lane": "In Progress",
            "created_date": stale,
            "modified_date": stale,
        },
        {"status": "running", "started_at": stale, "completed_at": None},
        now=now,
    )
    assert item is None


def test_lane_move_timestamp_does_not_revive_dead_running_work():
    now = time.time()
    stale = now - 40 * 60
    item = reconcile_work_status_item(
        {"ticket_id": 4, "status": "executing", "created_at": stale, "updated_at": stale},
        {
            "id": 4,
            "title": "Checkout",
            "workflow_status": "running",
            "lane": "In Progress",
            "created_date": stale,
            "modified_date": now,
        },
        {"status": "running", "started_at": stale, "completed_at": None},
        now=now,
        include_failures=True,
        explicit_ticket=True,
    )
    assert item is not None
    assert item["status"] != "running"


def test_cancelled_ticket_is_never_labelled_failed():
    now = time.time()
    item = reconcile_work_status_item(
        {"ticket_id": 12, "status": "cancelled", "created_at": now, "updated_at": now},
        {
            "id": 12,
            "title": "Cancelled checkout",
            "workflow_status": "cancelled",
            "lane": "In Progress",
            "created_date": now,
            "modified_date": now,
        },
        {"status": "failed", "started_at": now, "completed_at": now},
        now=now,
        include_failures=True,
        explicit_ticket=True,
    )
    assert item is not None
    assert item["status"] == "cancelled"
    assert item["status"] != "failed"
