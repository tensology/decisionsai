"""Regression tests for Wave 1 P0 tool edge-case fixes across all DecisionsAI tool domains."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest


# ── Batch A: Comms & Workspace ────────────────────────────────────────────────

def test_google_workspace_normalize_hoists_flattened_params() -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool.__new__(GoogleWorkspaceTool)
    out = tool.normalize_tool_args({"action": "read_email", "message_id": "msg-42"})
    assert out["action"] == "read_email"
    assert out["params"]["message_id"] == "msg-42"
    assert "message_id" not in out


def test_google_workspace_read_pdf_downloads_binary_first(monkeypatch) -> None:
    from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector

    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    connector.access_token = "tok"
    connector.last_error = None
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    monkeypatch.setattr(connector, "_extract_pdf_bytes_text", staticmethod(lambda b: "Extracted PDF text"))

    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        resp = Mock()
        resp.status_code = 200
        resp.content = b"%PDF-1.4 fake bytes"
        return resp

    monkeypatch.setattr("distr.core.agent.services.integrations.google_workspace.requests.get", fake_get)

    text = connector.read_pdf_from_drive("file-pdf-1")
    assert text == "Extracted PDF text"
    assert calls == ["https://www.googleapis.com/drive/v3/files/file-pdf-1?alt=media"]


def test_google_workspace_create_doc_fails_when_insertion_fails(monkeypatch) -> None:
    from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector

    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    connector.last_error = None
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    monkeypatch.setattr(connector, "_make_request", lambda method, url, **kw: None)

    result = connector._insert_plain_text("doc-123", "Hello world")
    assert result is None
    assert connector.last_error


def test_tensology_workspace_hoists_flattened_params_and_approved() -> None:
    from distr.core.agent.tools.integrations.tensology_workspace import TensologyWorkspaceTool

    tool = TensologyWorkspaceTool.__new__(TensologyWorkspaceTool)
    out = tool.normalize_tool_args({
        "action": "delete_mail",
        "message_id": "rec-1",
        "params": {"approved": True},
    })
    assert out["approved"] is True
    assert out["params"]["message_id"] == "rec-1"
    assert "approved" not in out["params"]


def test_whatsapp_toolkit_read_resolves_contact_and_normalizes_jid(monkeypatch) -> None:
    from distr.core.agent.tools.integrations import whatsapp_toolkit as wt

    tool = wt.WhatsAppToolkitTool.__new__(wt.WhatsAppToolkitTool)
    monkeypatch.setattr(tool, "_sync", lambda: {"ok": True})
    monkeypatch.setattr(wt, "_resolve_contact", lambda q, j: {"jid_phone": "27821234567"})
    captured = {}

    def fake_search(query, jid_phone, include_media, limit=50):
        captured.update(query=query, jid_phone=jid_phone)
        return [{"text": "reply from me", "from_me": True}]

    monkeypatch.setattr(tool, "_search_messages", fake_search)

    raw = tool._run(action="read", query="John")
    payload = json.loads(raw)
    assert captured == {"query": "", "jid_phone": "27821234567"}
    assert payload["messages"][0]["from_me"] is True


def test_send_file_to_telegram_fails_loudly_on_missing_explicit_path_and_arun_forwards_kwargs() -> None:
    from distr.core.agent.tools.integrations.send_file_to_telegram import SendFileToTelegramTool

    tool = SendFileToTelegramTool()
    res = tool._run(
        file_path="~/definitely_missing_file_xyz_999.pdf",
        last_user_message="send my invoice to telegram",
        is_telegram_request=True,
    )
    assert res.startswith("Error: File not found:")

    arun_res = asyncio.run(
        tool._arun(
            file_path="~/definitely_missing_file_xyz_999.pdf",
            is_telegram_request=True,
        )
    )
    assert arun_res.startswith("Error: File not found:")


def test_whatsapp_status_tool_surfaces_relay_http_error(monkeypatch) -> None:
    import requests
    from distr.core.agent.tools.integrations.whatsapp_status_tool import WhatsAppStatusTool

    class BadResp:
        def raise_for_status(self):
            raise requests.HTTPError("401 Unauthorized")

        def json(self):
            return {"error": "unauthorized"}

    monkeypatch.setattr("requests.get", lambda *a, **kw: BadResp())
    tool = WhatsAppStatusTool()
    res = tool._run(media_path="/tmp/fake.png")
    assert res["success"] is False
    assert "401 Unauthorized" in res["spoken_summary"]


# ── Batch B: Kanban & Workflows ───────────────────────────────────────────────

def test_kanban_input_priority_and_complexity_default_to_none() -> None:
    from distr.core.agent.tools.integrations.kanban_ticket.helpers import KanbanTicketInput

    inp = KanbanTicketInput(action="update_ticket", ticket_id=12, title="New title")
    assert inp.priority is None
    assert inp.complexity is None


def test_kanban_delete_board_and_delete_ticket_require_explicit_target() -> None:
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool

    tool = KanbanTicketTool.__new__(KanbanTicketTool)
    object.__setattr__(tool, "_last_ticket_id", 99)

    res_board = tool._action_delete_board(board_id=None, board_name="")
    assert "required for delete_board" in res_board

    res_ticket = tool._run(action="delete_ticket", ticket_id=0)
    assert "ticket_id is required" in res_ticket


def test_kanban_create_ticket_not_hijacked_when_title_supplied(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool

    tool = KanbanTicketTool.__new__(KanbanTicketTool)
    called = {}
    monkeypatch.setattr(
        tool,
        "_action_create_ticket",
        lambda **kw: (called.update(kw) or "created-ok"),
    )

    res = tool._run(
        action="create_ticket",
        title="Fix WhatsApp message sync bug",
        text="whatsapp messages came in broken on open board",
    )
    assert res == "created-ok"
    assert called["title"] == "Fix WhatsApp message sync bug"
    assert called["priority"] == "medium"
    assert called["complexity"] == "auto"


def test_workflow_reference_includes_step_id_and_continue_returns_3_tuple(monkeypatch) -> None:
    from distr.core.agent.tools.step_runner.workflow_tools import (
        ContinueWorkflowTool,
        _reference_workflow_block,
    )

    block = _reference_workflow_block({
        "id": 7,
        "name": "Deploy",
        "steps": [{"id": 42, "position": 0, "name": "Build", "action_type": "shell", "status": "pending"}],
    })
    assert "(step_id=42)" in block

    monkeypatch.setattr(
        "distr.core.workflow.workflow_resolve.resolve_workflow_id",
        lambda workflow_name=None: (None, "Workflow not found"),
    )
    tool = ContinueWorkflowTool()
    target = tool._resolve_run_target(run_id=None, workflow_id=None, workflow_name="Missing")
    assert len(target) == 3
    assert target == (None, "Workflow not found", "continue")


# ── Batch C: Files, Web, Vision & Git ─────────────────────────────────────────

def test_file_operations_full_path_without_dot_not_clobbered_to_desktop() -> None:
    from distr.core.agent.tools.files.file_operations import FileOperationsTool

    tool = FileOperationsTool()
    resolved = tool._resolve_path("/Users/paul/Desktop/myproject")
    assert resolved == "/Users/paul/Desktop/myproject"


def test_web_search_does_not_hijack_tech_or_travel_queries_to_weather() -> None:
    from distr.core.agent.tools.web.web_search import WebSearchTool

    tool = WebSearchTool()
    for q in ("hotel in Paris", "Windows 11 update", "Tailwind CSS docs", "photoshop tutorial", "screenshot tool", "latest Python version"):
        assert tool._detect_query_type(q) == "general", f"Misrouted {q!r}"
    assert tool._detect_query_type("weather in Cape Town") == "weather"
    assert tool._detect_query_type("is it cold outside today") == "weather"


def test_git_operations_explicit_unknown_project_does_not_fall_back(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.git_operations import GitOperationsTool

    tool = GitOperationsTool()
    monkeypatch.setattr(
        "distr.core.agent.tools.integrations.git_operations.get_project_path",
        lambda name: "/tmp/active_repo" if name == "current" else None,
    )
    res = tool._run(action="status", project_name="NonExistentProjectXYZ")
    assert "not found" in res.lower()
    assert "refusing to fall back" in res.lower()


def test_screenshot_analyzer_honors_explicit_region() -> None:
    from distr.core.agent.tools.vision.screenshot_analyzer import _resolve_capture_region

    assert _resolve_capture_region("window", None, "look at my screen") == "window"
    assert _resolve_capture_region("all", None, "check this") == "all"


def test_open_file_and_pdf_extractor_accept_explicit_paths(tmp_path: Path) -> None:
    from distr.core.agent.tools.files.open_file import OpenFileTool
    from distr.core.agent.tools.files.pdf_page_extractor import PDFPageExtractorTool

    sample = tmp_path / "notes.txt"
    sample.write_text("hi")
    assert OpenFileTool()._find_file(str(sample)) == str(sample)

    sample_pdf = tmp_path / "doc.pdf"
    sample_pdf.write_bytes(b"%PDF-1.4")
    assert PDFPageExtractorTool()._find_pdf(str(sample_pdf)) == str(sample_pdf)


# ── Batch D: System, Chat, Memory & Skills ────────────────────────────────────

def test_clear_chat_respects_confirm_false_and_works_sync() -> None:
    from distr.core.agent.tools.chat.clear_chat import ClearChatTool

    mgr = MagicMock()
    mgr.get_current_chat.return_value = 5
    mgr.clear_chat_messages.return_value = True
    tool = ClearChatTool(chat_manager=mgr)

    cancelled = tool._run(confirm=False)
    assert "not cleared" in cancelled.lower()
    mgr.clear_chat_messages.assert_not_called()

    cleared = tool._run(confirm=True)
    assert "cleared" in cleared.lower()
    mgr.clear_chat_messages.assert_called_once_with(5)


def test_push_skill_returns_error_on_invalid_target(tmp_path: Path) -> None:
    from distr.core.agent.tools.skills.push_skill import PushSkillTool

    tool = PushSkillTool()
    skill_dir = tmp_path / "my-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# My Skill\n")
    tool._resolve_skill = lambda sid: skill_dir  # type: ignore[method-assign]

    res = tool._run(skill_id="my-skill", project_path=str(tmp_path), target="invalid_cli")
    assert res.startswith("Error: Unknown target")
    assert "I installed the skill" not in res


def test_open_page_honors_valid_explicit_page_over_last_user_message(monkeypatch) -> None:
    from distr.core.agent.tools.chat.open_page import OpenPageTool

    tool = OpenPageTool()
    opened = {}
    def fake_open(p):
        opened["page"] = p
        return f"opened:{p}"

    monkeypatch.setattr(tool, "_open", fake_open)

    res = tool._run(page="settings", last_user_message="Open settings to check the logs")
    assert res == "opened:settings"
    assert opened["page"] == "settings"


def test_memory_score_returns_zero_on_no_hits() -> None:
    from distr.core.agent.tools.system.memory_tools import _score_section

    assert _score_section("quantum physics", "## Groceries\nMilk and eggs") == 0.0
    assert _score_section("groceries", "## Groceries\nMilk and eggs") > 1.0
