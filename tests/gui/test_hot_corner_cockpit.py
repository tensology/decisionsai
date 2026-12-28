"""Tests and visual verification for the hardened Development hot-corner cockpit."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6 import QtCore, QtTest, QtWidgets

from distr.gui import development_hot_corner as panel_module
from tests.gui.test_development_hot_corner import _app


@pytest.fixture(autouse=True)
def isolated_cockpit_preferences(monkeypatch, tmp_path):
    preferences = QtCore.QSettings(str(tmp_path / "cockpit.ini"), QtCore.QSettings.Format.IniFormat)
    monkeypatch.setattr(QtCore, "QSettings", lambda *_args: preferences)
    monkeypatch.setattr("distr.core.workflow.development_sidebar.load_pinned_boards", lambda: ["decisions:1"])


def _sample_groups():
    return [
        {
            "project_id": 1,
            "board_key": "decisions:1",
            "name": "DecisionsAI",
            "weekly_seconds": 5420,
            "has_terminal_commands": True,
            "terminal_running": True,
            "threads": [
                {
                    "chat_id": 101,
                    "title": "Harden desktop hot-corner cockpit",
                    "modified_at": 200.0,
                    "created_at": 200.0,
                    "source_type": "prompt",
                    "pinned": False,
                    "status": "running",
                    "active": True,
                    "elapsed_seconds": 1825,
                    "weekly_seconds": 1825,
                    "time_running": True,
                },
                {
                    "chat_id": 102,
                    "title": "Nightly harness regression sweep",
                    "modified_at": 190.0,
                    "created_at": 190.0,
                    "source_type": "automation",
                    "pinned": False,
                    "status": "running",
                    "active": True,
                    "elapsed_seconds": 240,
                    "weekly_seconds": 240,
                    "time_running": False,
                },
            ],
        },
        {
            "project_id": 2,
            "board_key": "decisions:2",
            "name": "BookingPortal",
            "weekly_seconds": 1200,
            "has_terminal_commands": True,
            "terminal_running": False,
            "threads": [
                {
                    "chat_id": 201,
                    "title": "Charter brochure PDF layout",
                    "modified_at": 150.0,
                    "created_at": 150.0,
                    "source_type": "prompt",
                    "pinned": False,
                    "status": "idle",
                    "active": False,
                    "elapsed_seconds": 1200,
                    "weekly_seconds": 1200,
                    "time_running": False,
                },
            ],
        },
    ]


def test_active_timer_strip_badges_and_footer_pulse(monkeypatch):
    app = _app()
    opened = []
    timer_updates = []
    groups = _sample_groups()
    monkeypatch.setattr(panel_module, "load_development_groups", lambda _p: groups)

    panel = panel_module.DevelopmentHotCornerPanel(
        enabled=False,
        open_path=opened.append,
        time_updater=lambda cid, action: timer_updates.append((cid, action)),
    )
    panel._proposals = [{"id": "p1", "title": "Review client invoice sync", "project_id": 1, "project_name": "DecisionsAI"}]
    panel._checkpoints = [{"token": "tok-1", "prompt": "Deploy v2.12 to production?", "chat_id": 101}]
    panel._refresh_threads()
    panel._render_checkpoints()
    panel._update_cockpit_chrome()
    panel.resize(400, 820)
    panel.show()
    app.processEvents()

    assert panel.active_timer_bar.isVisible()
    assert panel.active_timer_clock.text() == "00:30:25"
    assert panel._nav_badges["incoming"].isVisible() and panel._nav_badges["incoming"].text() == "1"
    assert panel._nav_badges["automations"].isVisible() and panel._nav_badges["automations"].text() == "1"
    assert panel._nav_badges["workflows"].isVisible() and panel._nav_badges["workflows"].text() == "1"
    assert panel._nav_badges["terminals"].isVisible() and panel._nav_badges["terminals"].text() == "1"
    assert panel.quick_actions["Incoming"].text() == "Incoming"
    assert "2 running" in panel.footer_pulse.text()
    assert "1 waiting" in panel.footer_pulse.text()
    assert "1 terminal" in panel.footer_pulse.text()
    assert "1 proposal" in panel.footer_pulse.text()

    panel.active_timer_title.click()
    assert opened == ["/development/threads/101/"]
    panel.active_timer_pause.click()
    assert timer_updates == [(101, "pause")]
    assert panel.status_banner.isVisible()
    assert panel.status_banner.text() == "Timer paused"

    panel.close()
    panel.deleteLater()
    app.processEvents()


def test_inline_checkpoint_approval_resolves_without_browser_bounce(monkeypatch):
    app = _app()
    opened = []
    resolved = []
    monkeypatch.setattr(panel_module, "load_development_groups", lambda _p: _sample_groups())
    monkeypatch.setattr(
        panel_module,
        "resolve_desktop_checkpoint",
        lambda token, action: resolved.append((token, action)) or {"success": True},
    )

    panel = panel_module.DevelopmentHotCornerPanel(enabled=False, open_path=opened.append)
    panel._checkpoints = [{"token": "chk-42", "prompt": "Approve database migration?", "chat_id": 101}]
    panel._refresh_threads()
    panel._render_checkpoints()
    panel._update_cockpit_chrome()
    panel.resize(400, 720)
    panel.show()
    app.processEvents()

    assert panel.approvals_box.isVisible()
    approve_btn = panel.findChild(QtWidgets.QPushButton, "developmentCheckpointApprove")
    assert approve_btn is not None
    approve_btn.click()

    deadline = time.monotonic() + 2.0
    while panel._checkpoint_busy and time.monotonic() < deadline:
        app.processEvents()
        QtTest.QTest.qWait(10)

    assert resolved == [("chk-42", "approve")]
    assert panel._checkpoints == []
    assert not panel.approvals_box.isVisible()
    assert opened == []
    assert panel.status_banner.text() == "Checkpoint approved"

    panel.close()
    panel.deleteLater()
    app.processEvents()


def test_filter_scope_tabs_and_quick_capture_dispatch(monkeypatch):
    app = _app()
    opened = []
    created = []
    monkeypatch.setattr(panel_module, "load_development_groups", lambda _p: _sample_groups())

    panel = panel_module.DevelopmentHotCornerPanel(
        enabled=False,
        open_path=opened.append,
        thread_factory=lambda **kwargs: created.append(kwargs) or 999,
    )
    panel._refresh_threads()
    panel.resize(400, 760)
    panel.show()
    app.processEvents()

    # Filter narrows tree without losing sections
    panel.search_input.setText("BookingPortal")
    app.processEvents()
    pinned_board = next(item for item, g in panel._project_rows if g["project_id"] == 1)
    booking_board = next(item for item, g in panel._project_rows if g["project_id"] == 2)
    assert pinned_board.isHidden()
    assert not booking_board.isHidden()

    # Scope tab Pinned shows only pinned section
    panel.search_input.clear()
    panel.scope_buttons["pinned"].click()
    app.processEvents()
    assert not panel._section_rows["pinned"].isHidden()
    assert panel._section_rows["projects"].isHidden()

    # Scope tab Active hides idle-only boards
    panel.scope_buttons["active"].click()
    app.processEvents()
    assert not pinned_board.isHidden()
    assert booking_board.isHidden()

    # Quick capture with "> prompt" creates thread in pinned project
    panel.scope_buttons["all"].click()
    panel.search_input.setText("> Fix checkout webhook retry")
    app.processEvents()
    assert panel.quick_send_btn.isVisible()
    panel.search_input.returnPressed.emit()
    app.processEvents()

    assert len(created) == 1
    assert created[0]["title"] == "Fix checkout webhook retry"
    assert created[0]["project_id"] == 1
    assert created[0]["board_key"] == "decisions:1"
    assert opened == ["/development/threads/999/"]
    assert panel.search_input.text() == ""

    panel.close()
    panel.deleteLater()
    app.processEvents()


def test_column5_terminal_toggle_runs_natively_without_browser_bounce(monkeypatch):
    app = _app()
    opened = []
    toggles = []
    monkeypatch.setattr(panel_module, "load_development_groups", lambda _p: _sample_groups())
    monkeypatch.setattr(
        panel_module,
        "toggle_desktop_project_terminal",
        lambda pid, running: toggles.append((pid, running)) or {"success": True, "message": "Terminals stopped"},
    )

    panel = panel_module.DevelopmentHotCornerPanel(enabled=False, open_path=opened.append)
    panel._refresh_threads()
    pinned_board = next(item for item, g in panel._project_rows if g["project_id"] == 1)
    panel._handle_item_click(pinned_board, 5)

    deadline = time.monotonic() + 2.0
    while panel._terminal_busy and time.monotonic() < deadline:
        app.processEvents()
        QtTest.QTest.qWait(10)

    assert toggles == [(1, True)]
    assert opened == []
    assert panel.status_banner.text() == "Terminals stopped"

    panel.close()
    panel.deleteLater()
    app.processEvents()


def test_background_live_sync_does_not_block_ui_thread(monkeypatch):
    app = _app()
    gate = threading.Event()
    groups = _sample_groups()

    def slow_loader(_provider):
        gate.wait(2.0)
        return groups

    monkeypatch.setattr(panel_module, "load_development_groups", slow_loader)
    panel = panel_module.DevelopmentHotCornerPanel(enabled=False)

    t0 = time.monotonic()
    panel._schedule_live_sync(t0)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.15
    assert panel._live_sync_future is not None

    gate.set()
    deadline = time.monotonic() + 2.0
    while not panel._live_sync_future.done() and time.monotonic() < deadline:
        QtTest.QTest.qWait(10)
    panel._poll_live_sync(time.monotonic())
    assert panel._live_sync_future is None
    assert len(panel._project_rows) == 2

    panel.close()
    panel.deleteLater()
    app.processEvents()


def test_render_cockpit_visual_states(monkeypatch, tmp_path):
    app = _app()
    out_dir = Path(os.environ.get("COCKPIT_VISUAL_DIR", str(tmp_path)))
    out_dir.mkdir(parents=True, exist_ok=True)
    groups = _sample_groups()
    monkeypatch.setattr(panel_module, "load_development_groups", lambda _p: groups)

    panel = panel_module.DevelopmentHotCornerPanel(enabled=False)
    panel._proposals = [
        {"id": "p1", "title": "Confirm Stripe webhook signature fix before release", "project_id": 1, "project_name": "DecisionsAI"},
    ]
    panel._checkpoints = [
        {"token": "chk-1", "prompt": "Deploy DecisionsAI v2.12 to staging after 42 passing tests?", "chat_id": 101},
    ]
    panel._refresh_threads()
    panel._render_checkpoints()
    panel._update_cockpit_chrome()
    panel.resize(400, 820)
    panel.show()
    app.processEvents()
    assert panel.grab().save(str(out_dir / "cockpit-full-active.png"))

    # Capture quick-capture + active scope + status banner
    panel.scope_buttons["active"].click()
    panel.search_input.setText("> Audit hot-corner ergonomics")
    panel._show_status("Terminals started for DecisionsAI")
    app.processEvents()
    assert panel.grab().save(str(out_dir / "cockpit-filtered-capture.png"))

    # Capture quiet idle state
    panel.search_input.clear()
    panel._clear_status_banner()
    panel.scope_buttons["all"].click()
    panel._proposals = []
    panel._checkpoints = []
    idle_groups = [
        {
            "project_id": 1,
            "board_key": "decisions:1",
            "name": "DecisionsAI",
            "weekly_seconds": 3600,
            "has_terminal_commands": True,
            "terminal_running": False,
            "threads": [],
        },
        {
            "project_id": 2,
            "board_key": "decisions:2",
            "name": "BookingPortal",
            "weekly_seconds": 0,
            "has_terminal_commands": False,
            "terminal_running": False,
            "threads": [],
        },
    ]
    panel._refresh_threads(idle_groups)
    panel._render_checkpoints()
    panel._update_cockpit_chrome()
    panel.resize(400, 680)
    app.processEvents()
    assert panel.grab().save(str(out_dir / "cockpit-quiet-idle.png"))

    panel.close()
    panel.deleteLater()
    app.processEvents()
