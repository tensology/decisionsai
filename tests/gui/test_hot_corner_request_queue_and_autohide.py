"""Tests for the desktop hot-corner Queued Requests panel and screenshot auto-hide recovery."""
from __future__ import annotations

import os
import time

from PySide6 import QtCore, QtWidgets
import pytest

from distr.core.agent import job_queue as jq
from distr.gui.development_hot_corner import DevelopmentHotCornerPanel


@pytest.fixture()
def isolated_queue(tmp_path, monkeypatch):
    db_file = tmp_path / "queue_test.db"
    monkeypatch.setenv("DECISIONS_QUEUE_DB_PATH", str(db_file))
    q = jq.AgentJobQueue(db_path=db_file)
    monkeypatch.setattr(jq, "_GLOBAL_QUEUE", q)
    return q, db_file


def test_cross_process_queue_lifecycle_sorting_and_controls(isolated_queue):
    """Requests from Telegram, Remote, and Desktop persist across instances;
    Stop moves items to the bottom; Archive hides; Delete removes permanently."""
    q_agent, db_file = isolated_queue
    q_gui = jq.AgentJobQueue(db_path=db_file)  # Separate instance simulating GUI process

    tg_id = q_agent.track_request("Rework image with shade cloth", channel="telegram")
    dt_id = q_agent.track_request("Extract routine to MD table", channel="desktop")
    rm_id = q_agent.track_request("Check server status", channel="remote")

    snap = q_gui.snapshot(limit=20)
    assert len(snap) == 3
    assert {j["channel"] for j in snap} == {"telegram", "desktop", "remote"}

    # Pause & Resume
    assert q_gui.pause_job(tg_id) is True
    assert q_agent.is_paused(tg_id) is True
    assert q_gui.resume_job(tg_id) is True
    assert q_agent.is_paused(tg_id) is False

    # Stop moves item to bottom of queue
    assert q_gui.stop_job(rm_id) is True
    assert q_agent.is_stopped(rm_id) is True
    snap2 = q_gui.snapshot(limit=20)
    assert snap2[-1]["job_id"] == rm_id
    assert snap2[-1]["status"] == "stopped"

    # Archive hides stopped item from active snapshot
    assert q_gui.archive_job(rm_id) is True
    assert all(j["job_id"] != rm_id for j in q_gui.snapshot(limit=20))

    # Stop & Delete permanently removes item
    assert q_gui.stop_job(dt_id) is True
    assert q_gui.delete_job(dt_id) is True
    assert q_gui.get_status(dt_id) is None


def test_hot_corner_panel_bottom_scrollable_queue_and_screenshot_freeze_recovery(isolated_queue, monkeypatch):
    """Verifies:
    1. Queued Requests sits below self.tree in its own QScrollArea, expanded by default.
    2. Play/Pause, Stop (moves to bottom), Archive, and Delete buttons render & work.
    3. Stuck _keyboard_mode / _hiding after a macOS screenshot recovers on _tick() and unpin.
    """
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    q, _ = isolated_queue
    tg_id = q.track_request("Rework image with green shade cloth", channel="telegram")
    dt_id = q.track_request("Extract routine into Downloads", channel="desktop")

    panel = DevelopmentHotCornerPanel(
        enabled=False,
        open_path=lambda _url: None,
        pinned_project_ids=[],
        pin_saver=lambda _ids: None,
    )
    try:
        panel.resize(400, 760)
        panel.show()
        app.processEvents()
        panel._render_agent_queue()
        assert panel.agent_queue_box.isVisible()
        assert panel._agent_queue_scroll.isVisible()

        # Verify agent_queue_box is positioned AFTER self.tree in the vertical layout
        content_layout = panel._content.layout()
        tree_idx = content_layout.indexOf(panel.tree)
        queue_idx = content_layout.indexOf(panel.agent_queue_box)
        assert tree_idx >= 0 and queue_idx > tree_idx

        # Exercise Play/Pause -> Stop -> Archive via panel's queue actions
        panel._queue_action("pause", tg_id)
        assert q.get_status(tg_id) == "paused"
        panel._queue_action("resume", tg_id)
        assert q.get_status(tg_id) == "running"
        panel._queue_action("stop", tg_id)
        assert q.get_status(tg_id) == "stopped"
        assert q.snapshot()[-1]["job_id"] == tg_id

        panel._queue_action("archive", tg_id)
        assert all(j["job_id"] != tg_id for j in q.snapshot())

        panel._queue_action("stop", dt_id)
        panel._queue_action("delete", dt_id)
        assert q.get_status(dt_id) is None

        # Screenshot freeze recovery: stuck _keyboard_mode + unpin must release and allow auto-hide
        panel._keyboard_mode = True
        panel._hiding = True
        panel.panel_pin.setChecked(True)
        panel.panel_pin.setChecked(False)
        assert panel._keyboard_mode is False
        assert panel._hiding is False

        # Even without unpinning, losing active window while pointer is outside releases _keyboard_mode
        panel._enabled = True
        panel._keyboard_mode = True
        panel._last_inside_at = time.monotonic() - 10.0
        panel.show()
        monkeypatch.setattr(panel, "isActiveWindow", lambda: False)
        monkeypatch.setattr(panel, "_pointer_inside", lambda _pt: False)
        monkeypatch.setattr(panel, "_screen_at_hot_corner", lambda _pt: None)
        panel._tick()
        assert panel._keyboard_mode is False
        assert panel._hiding is True
    finally:
        panel._timer.stop()
        panel._agent_queue_timer.stop()
        panel.close()
        app.processEvents()
