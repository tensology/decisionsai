"""Regression tests for Wave 3 P2 batch operations, truncation notices, and tool polish."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest


def test_kanban_batch_move_update_and_delete(monkeypatch) -> None:
    from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool

    tool = KanbanTicketTool.__new__(KanbanTicketTool)
    moved = []
    deleted = []
    monkeypatch.setattr(tool, "_action_move_ticket", lambda tid, lane, **kw: (moved.append((tid, lane)) or f"Moved #{tid}"))
    monkeypatch.setattr(tool, "_action_delete_ticket", lambda tid: (deleted.append(tid) or f"Deleted #{tid}"))

    res_move = tool._run(action="move_ticket", ticket_ids=[10, 11, 12], lane_name="QA")
    assert "Moved 3 ticket(s)" in res_move
    assert moved == [(10, "QA"), (11, "QA"), (12, "QA")]

    res_del = tool._run(action="delete_ticket", ticket_ids=[10, 11])
    assert "Processed delete for 2 ticket(s)" in res_del
    assert deleted == [10, 11]


def test_work_ops_handles_multiple_ticket_ids_explicitly(monkeypatch) -> None:
    from distr.core.agent.tools.system.work_ops_tool import WorkOpsTool

    monkeypatch.setattr("distr.core.kanban.work_ops.work_status", lambda tid=None, **kwargs: {"ticket_id": tid})
    tool = WorkOpsTool()

    res_multi = tool._run(action="status", ticket_ids=[1, 2])
    assert "Checked status for 2 tickets" in res_multi

    res_send_multi = tool._run(action="send", ticket_ids=[1, 2])
    assert res_send_multi.startswith("Error: work_ops send accepts one ticket_id")


def test_pdf_page_extractor_parses_page_ranges() -> None:
    from distr.core.agent.tools.files.pdf_page_extractor import PDFPageExtractorTool

    assert PDFPageExtractorTool._parse_page_spec(None, "1-3, 5, 2") == [1, 2, 3, 5]
    assert PDFPageExtractorTool._parse_page_spec(4, None) == [4]


def test_ytdlp_normalize_urls_preserves_commas_inside_single_url() -> None:
    from distr.core.agent.tools.integrations.ytdlp_download import YtdlpDownloadTool

    tool = YtdlpDownloadTool()
    single = "https://example.com/watch?v=abc&tags=one,two,three"
    assert tool._normalize_urls(single) == [single]

    multi = "https://youtu.be/aaa, https://youtu.be/bbb"
    assert tool._normalize_urls(multi) == ["https://youtu.be/aaa", "https://youtu.be/bbb"]


def test_git_diff_shows_both_unstaged_and_staged_changes(monkeypatch, tmp_path) -> None:
    from distr.core.agent.tools.integrations.git_operations import GitOperationsTool

    (tmp_path / ".git").mkdir()

    def fake_git(args, cwd=None, timeout=30):
        if args == ["diff"]:
            return True, "diff --unstaged"
        if args == ["diff", "--staged"]:
            return True, "diff --staged"
        return False, ""

    monkeypatch.setattr("distr.core.agent.tools.integrations.git_operations.run_git_command", fake_git)
    out = GitOperationsTool()._diff(str(tmp_path))
    assert "Unstaged changes:" in out
    assert "Staged changes:" in out


def test_git_clone_forwards_branch(monkeypatch, tmp_path) -> None:
    from distr.core.agent.tools.integrations.git_operations import GitOperationsTool

    captured = {}

    def fake_git(args, cwd=None, timeout=30):
        captured["args"] = args
        return True, "Cloned"

    monkeypatch.setattr("distr.core.agent.tools.integrations.git_operations.run_git_command", fake_git)
    target = str(tmp_path / "repo_clone")
    out = GitOperationsTool()._clone("https://github.com/org/repo.git", target, branch="dev")
    assert "Successfully cloned" in out
    assert captured["args"] == ["clone", "-b", "dev", "https://github.com/org/repo.git", target]


def test_planning_tool_reports_truncation_metadata(monkeypatch) -> None:
    from distr.core.agent.tools.system.planning_tool import PlanningTool

    tool = PlanningTool()
    monkeypatch.setattr(tool, "_resolve_project_id", lambda pid, pname, cid: (1, "Demo"))
    monkeypatch.setattr("distr.core.planning.sections.plan_sections", lambda pid: [])
    monkeypatch.setattr("distr.core.planning.sections.plan_sections_prompt_text", lambda secs: "A" * 500)

    payload = json.loads(tool._run(action="sections", project_id=1, max_chars=100))
    assert payload["total_chars"] == 500
    assert payload["truncated"] is True
    assert len(payload["plan"]) == 100


def test_update_steps_reports_persisted_false_when_no_chat_id(monkeypatch) -> None:
    from distr.core.agent.tools.chat.update_steps import UpdateStepsTool

    tool = UpdateStepsTool()
    monkeypatch.setattr(tool, "_resolve_chat_id", lambda cid: None)
    payload = json.loads(tool._run(steps=[{"title": "Step 1", "status": "done"}]))
    assert payload["persisted"] is False
    assert payload["ok"] is False


def test_registry_search_supports_multi_word_queries() -> None:
    from types import SimpleNamespace
    from distr.core.agent.tools.registry import ToolRegistry

    reg = ToolRegistry()
    fake_tool = SimpleNamespace(name="google_workspace", description="Manage Google Calendar recurring events and Gmail")
    reg.register(fake_tool, "builtin")
    assert reg.search("calendar gmail") == [fake_tool]
    assert reg.search("calendar slack") == []


def test_web_search_format_news_includes_url_date_and_snippet() -> None:
    from distr.core.agent.tools.web.web_search import format_news_results

    out = format_news_results(
        [{"title": "AI Release", "source": "Reuters", "date": "2026-12-13", "url": "https://example.com/ai", "body": "New model launched."}],
        "AI",
    )
    assert "https://example.com/ai" in out
    assert "Reuters" in out
    assert "2026-12-13" in out
    assert "New model launched." in out


def test_video_transcriber_validates_output_format(tmp_path) -> None:
    from distr.core.agent.tools.media.video_transcriber import VideoTranscriberTool

    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"fake")
    res = VideoTranscriberTool()._run(str(vid), output_format="json")
    assert "Unsupported output_format" in res


def test_scheduled_action_cancel_requires_explicit_target() -> None:
    from distr.core.agent.tools.step_runner.workflow_tools import ScheduledActionTool

    res = ScheduledActionTool()._run(action="cancel")
    assert "workflow_id or title is required" in res
