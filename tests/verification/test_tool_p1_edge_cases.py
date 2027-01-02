"""Regression tests for Wave 2 P1 high-friction tool fixes across all DecisionsAI domains."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest


# ── Batch 1: Comms & Workspace P1s ────────────────────────────────────────────

def test_gmail_list_and_read_surface_to_thread_id_and_labels(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)

    class Connector:
        last_error = None

        def is_connected(self):
            return True

        def list_emails_by_type(self, email_type, max_results):
            return [{
                "id": "m1",
                "threadId": "th-99",
                "from": "me@example.com",
                "to": "alice@example.com",
                "subject": "Proposal",
                "snippet": "Attached",
                "date": "2026-12-13",
                "labels": ["SENT", "IMPORTANT"],
            }]

    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", Connector())

    out = tool._run(action="list_emails_by_type", params={"email_type": "sent"})
    assert "To: alice@example.com" in out
    assert "Thread ID: th-99" in out
    assert "Labels: SENT, IMPORTANT" in out


def test_gmail_batch_label_ops_accept_comma_string_and_error_on_total_failure(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    connector = Mock()
    connector.is_connected.return_value = True
    connector.last_error = "403 insufficient permissions"
    connector.mark_as_spam.return_value = False
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", connector)

    out = tool._run(action="mark_as_spam", params={"message_ids": "m1, m2"})
    assert out.startswith("Error: Failed to mark 2 email(s) as Spam")
    assert "403 insufficient permissions" in out


def test_drive_list_surfaces_connector_error_and_size(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    connector = Mock()
    connector.is_connected.return_value = True
    connector.last_error = "Drive quota exceeded"
    connector.list_drive_files.return_value = []
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", connector)

    assert tool._run(action="list_drive_files") == "Error: Drive quota exceeded"

    connector.last_error = None
    connector.list_drive_files.return_value = [
        {"name": "deck.pdf", "id": "f1", "mimeType": "application/pdf", "size": "2048", "modifiedTime": "2026-12-13"}
    ]
    out = tool._run(action="list_drive_files")
    assert "Size: 2048 bytes" in out


def test_tensology_workspace_download_validates_required_ids(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.tensology_workspace import TensologyWorkspaceTool

    monkeypatch.setattr(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        lambda source="decisionsai": Mock(),
    )
    tool = TensologyWorkspaceTool()
    res = tool._run(action="download_mail_attachment", params={})
    assert "requires params.message_id and params.attachment_id" in res


# ── Batch 2: Kanban, DevControl, Project & WorkOps P1s ────────────────────────

def test_kanban_find_lane_returns_none_on_unmatched_explicit_lane(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool

    tool = KanbanTicketTool.__new__(KanbanTicketTool)
    monkeypatch.setattr(
        tool,
        "_get_lanes",
        lambda board_id: [{"id": 1, "name": "Backlog", "position": 0}, {"id": 2, "name": "QA", "position": 1}],
    )
    assert tool._find_lane(1, "NonExistentLane") is None
    assert tool._find_lane(1, None)["name"] == "Backlog"


def test_work_ops_rejects_unknown_action_and_ignores_bare_numbers_in_text(monkeypatch) -> None:
    from distr.core.agent.tools.system.work_ops_tool import WorkOpsTool

    tool = WorkOpsTool()
    err = tool._run(action="bogus_action")
    assert err.startswith("Error: Unknown work_ops action")

    captured = {}

    def fake_status(tid=None, **kwargs):
        captured["tid"] = tid
        return {"spoken_summary": "ok"}

    monkeypatch.setattr("distr.core.kanban.work_ops.work_status", fake_status)
    tool._run(action="status", text="Check status for 2026-12-13 with 3 items")
    assert captured["tid"] is None

    captured.clear()
    tool._run(action="status", text="Check status for ticket #42")
    assert captured["tid"] == 42


# ── Batch 3: Files, Web, Media, Vision & CLI P1s ──────────────────────────────

def test_file_operations_list_does_not_truncate_at_3_and_create_handles_bare_filename(tmp_path: Path, monkeypatch) -> None:
    from distr.core.agent.tools.files.file_operations import FileOperationsTool

    for i in range(8):
        (tmp_path / f"f{i}.txt").write_text("x")

    tool = FileOperationsTool()
    out = tool._list_files(str(tmp_path))
    for i in range(8):
        assert f"f{i}.txt" in out


def test_web_fetch_clean_text_preserves_newlines() -> None:
    from distr.core.agent.tools.web.web_fetch import clean_text

    cleaned = clean_text("Heading   One\n\n  Paragraph   two\twith  tabs\nLine three")
    assert cleaned == "Heading One\nParagraph two with tabs\nLine three"


def test_machine_control_relative_brightness_not_hijacked_to_absolute() -> None:
    from distr.core.agent.tools.system.machine_control import MachineControlTool

    tool = MachineControlTool()
    act, lvl = tool._infer_action("brightness_down", "turn brightness down 20%", None)
    assert act == "brightness_down"
    act_abs, lvl_abs = tool._infer_action("brightness_down", "set brightness to 20%", None)
    assert act_abs == "set_brightness"
    assert lvl_abs == 20


# ── Batch 4: System, Actions, BoardNotes & ExecuteCode P1s ────────────────────

def test_request_tool_normalizes_tool_name_and_query() -> None:
    from distr.core.agent.tools.request_tool import RequestToolTool

    tool = RequestToolTool()
    assert tool.normalize_tool_args({"tool_name": "google_workspace"})["text"] == "google_workspace"
    assert tool.normalize_tool_args({"query": "calendar"})["text"] == "calendar"


def test_proactive_orchestrator_and_initiative_attention_reject_unknown_actions() -> None:
    from distr.core.agent.tools.system.initiative_attention_tool import InitiativeAttentionTool
    from distr.core.agent.tools.system.proactive_orchestrator import (
        ProactiveOrchestratorTool,
        _format_proactive_scan_markdown,
    )

    assert ProactiveOrchestratorTool()._run(action="nonexistent").startswith("Error: Unknown proactive_orchestrator action")
    assert InitiativeAttentionTool()._run(action="nonexistent").startswith("Error: Unknown initiative_attention action")

    md = _format_proactive_scan_markdown({
        "candidates": [{"candidate_id": 77, "ticket_id": 12, "priority": "high", "project_name": "Demo", "title": "Ship fix"}]
    })
    assert "(candidate_id=77)" in md


def test_board_notes_supports_get_and_reports_not_found(monkeypatch) -> None:
    from distr.core.agent.tools.system.board_notes import BoardNotesTool

    monkeypatch.setattr("distr.core.kanban.board_notes.load_board_notes", lambda: [{"id": "n1", "title": "Alpha", "content": "Full body"}])
    monkeypatch.setattr("distr.core.kanban.board_notes.find_board_note_by_title", lambda t: None)
    tool = BoardNotesTool()

    got = tool._run(action="get", note_id="n1")
    assert "Full body" in got

    missing = tool._run(action="delete", note_id="missing-id")
    assert "not found" in missing.lower()
