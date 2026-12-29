"""Tests for automatic Request Queue archiving every N completed items and General settings persistence."""

from __future__ import annotations

from distr.core.agent.job_queue import AgentJobQueue
from distr.gui.web.routes.settings._shared import GeneralSettings


def test_queue_auto_archives_every_5_completed_requests(tmp_path):
    db_file = tmp_path / "queue.db"
    queue = AgentJobQueue(db_path=db_file, auto_archive_every=5)

    # Keep one active running request — it must never be archived
    active_id = queue.track_request("Active long task", channel="desktop")

    # Finish 4 requests: all 4 + active remain visible
    for i in range(4):
        jid = queue.track_request(f"Task {i + 1}", channel="desktop")
        queue.finish_request(jid, status="done", summary="ok")

    snap = queue.snapshot(limit=20)
    assert len(snap) == 5
    assert sum(1 for r in snap if r["status"] == "done") == 4

    # Finish the 5th request: all 5 completed items auto-archive; active stays
    fifth = queue.track_request("Task 5", channel="desktop")
    queue.finish_request(fifth, status="done", summary="ok")

    snap_after = queue.snapshot(limit=20)
    assert [r["job_id"] for r in snap_after] == [active_id]
    assert snap_after[0]["status"] == "running"


def test_queue_auto_archive_disabled_when_zero(tmp_path):
    db_file = tmp_path / "queue_off.db"
    queue = AgentJobQueue(db_path=db_file, auto_archive_every=0)

    for i in range(7):
        jid = queue.track_request(f"Task {i + 1}", channel="desktop")
        queue.finish_request(jid, status="done", summary="ok")

    assert len(queue.snapshot(limit=20)) == 7


def test_general_settings_model_validates_queue_auto_archive_every():
    default_cfg = GeneralSettings()
    assert default_cfg.queue_auto_archive_every == 5
    assert GeneralSettings(queue_auto_archive_every=0).queue_auto_archive_every == 0
    assert GeneralSettings(queue_auto_archive_every=12).queue_auto_archive_every == 12
