"""Dev-agent tools across harnesses + calendar + approvals. Temp HOME/DB only."""
import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from distr.core.workflow import dev_agent_tools as t
from distr.core.workflow import dev_agent_mcp as bridge

SECRET = "TOKEN-SHOULD-NEVER-APPEAR-123"
ALL_TOOLS = {"image_generate", "vision_analyze", "video_generate", "calendar", "files", "browser", "approval_wait", "select_thread", "open_thread", "gmail_search"}
MUTATING_DEV_TOOLS = {"image_generate", "video_generate", "files", "browser"}


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path / "db"))
    monkeypatch.setenv("DECISIONS_MCP_SERVER_TOKEN", SECRET)
    monkeypatch.setenv("DECISIONS_CHAT_ID", "7")
    monkeypatch.setenv("DECISIONS_TURN_ID", "3")
    monkeypatch.delenv("DECISIONS_CURSOR_DEV_MCP", raising=False)


def _task(**kw):
    from distr.core.project_cli_backends.base import ProjectTask
    kw.setdefault("folder", "/tmp/p")
    return ProjectTask(project_id=1, project_name="P", instruction="do", **kw)


NON_DEV = [dict(origin="workflow"),
           dict(origin="development", adapter_options={"disable_tools": True}),
           dict(origin="development", adapter_options={"disable_dev_agent_tools": True}),
           dict(origin="development", adapter_options={"disable_dev_media_tools": True}),
           dict(origin="development", adapter_options={"proposal_only": True})]


def _backend(cls_name):
    from distr.core.project_cli_backends import registry as r
    return getattr(r, cls_name)()


# ---------- exposure ----------
def test_exposed_tools_generic_hide_stub_and_speech(monkeypatch):
    names = set(t.exposed_tools())
    assert ALL_TOOLS <= names
    assert "gmail_search" in names
    assert "computer_use" not in names
    monkeypatch.setitem(t.TOOL_SCHEMAS, "speak_text_directly", {"description": "x", "parameters": {"type": "object", "properties": {}}})
    monkeypatch.setitem(t.DISPATCH, "speak_text_directly", lambda **_: {"ok": True})
    monkeypatch.setitem(t.TOOL_SCHEMAS, "files_new", {"description": "x", "parameters": {"type": "object", "properties": {}}})
    monkeypatch.setitem(t.DISPATCH, "files_new", lambda **_: {"ok": True})
    names = set(t.exposed_tools())
    assert "files_new" in names and "speak_text_directly" not in names
    assert not t.call_tool("speak_text_directly", {})["ok"]


def test_bridge_gated_by_env(monkeypatch):
    monkeypatch.delenv("DECISIONS_DEV_AGENT_TOOLS", raising=False)
    assert bridge.list_specs() == []
    assert not bridge.run_tool("calendar", {"action": "list"})["ok"]
    monkeypatch.setenv("DECISIONS_DEV_AGENT_TOOLS", "1")
    specs = {s["name"]: s for s in bridge.list_specs()}
    assert ALL_TOOLS <= set(specs)
    assert "gmail_search" in specs
    assert "start_image" in specs["video_generate"]["inputSchema"]["properties"]
    assert bridge.run_tool("computer_use", {"goal": "x"})["ok"] is False


def test_bridge_mcp_protocol_lists_tools(monkeypatch):
    monkeypatch.setenv("DECISIONS_DEV_AGENT_TOOLS", "1")
    from mcp import types
    server = bridge.build_server()
    handler = server.request_handlers[types.ListToolsRequest]
    res = asyncio.run(handler(types.ListToolsRequest(method="tools/list")))
    assert {tl.name for tl in res.root.tools} >= {"calendar", "video_generate"}


# ---------- per-harness command injection ----------
def test_claude_dev_turn_gets_mcp_config_before_p():
    cmd = _backend("ClaudeCodeBackend")._build_command("claude", _task(origin="development", chat_id=7))
    i = cmd.index("--mcp-config")
    cfg = json.loads(cmd[i + 1])["mcpServers"]["decisions_dev"]
    assert cfg["args"] == ["-m", "distr.core.workflow.dev_agent_mcp"] and cfg["env"]["DECISIONS_DEV_AGENT_TOOLS"] == "1"
    assert cfg["env"]["DECISIONS_CHAT_ID"] == "7"
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__decisions_dev"
    assert i < cmd.index("-p") and cmd[-1] == "do"
    assert SECRET not in " ".join(cmd)


def test_codex_dev_turn_gets_per_run_mcp_servers():
    cmd = _backend("CodexBackend")._build_command("codex", _task(origin="development", chat_id=7))
    joined = " ".join(cmd)
    assert "mcp_servers.decisions_dev.command=" in joined and "dev_agent_mcp" in joined
    assert "mcp_servers.decisions_dev.tool_timeout_sec=180" in joined
    assert 'DECISIONS_DEV_AGENT_TOOLS="1"' in joined and SECRET not in joined
    assert cmd[-1].endswith("do")


@pytest.mark.parametrize("kw", NON_DEV)
def test_non_dev_turns_get_no_tools(kw, monkeypatch):
    from distr.core.project_cli_backends.registry import _pi_print_command, _cursor_dev_mcp_install
    assert "--mcp-config" not in _backend("ClaudeCodeBackend")._build_command("claude", _task(**kw))
    assert "decisions_dev" not in " ".join(_backend("CodexBackend")._build_command("codex", _task(**kw)))
    assert "--approve-mcps" not in _backend("CursorBackend")._build_command("cursor-agent", _task(**kw))
    assert _cursor_dev_mcp_install(_task(**kw)) is None
    assert not any(str(c).endswith("dev_media_tools.ts") for c in _pi_print_command("pi", _task(**kw)))


def test_read_only_development_turns_still_get_gmail_search(tmp_path):
    from distr.core.project_cli_backends.registry import _pi_print_command, _dev_tool_env, _cursor_dev_mcp_install
    task = _task(origin="development", folder=str(tmp_path), adapter_options={"read_only_expected": True})
    pi_cmd = _pi_print_command("pi", task)
    assert any(str(c).endswith("dev_media_tools.ts") for c in pi_cmd)
    assert any(str(c).endswith("read_only_exec.ts") for c in pi_cmd)
    assert set(pi_cmd[pi_cmd.index("--tools") + 1].split(",")) == {"read", "grep", "find", "ls", "exec", "gmail_search"}
    joined = " ".join(map(str, pi_cmd))
    assert "bash" not in pi_cmd and "+bash" not in joined
    assert "edit" not in pi_cmd and "+edit" not in joined
    assert "write" not in pi_cmd and "+write" not in joined
    env = _dev_tool_env(task)
    assert env["DECISIONS_DEV_TOOLS_READONLY"] == "1"
    from distr.core.project_cli_backends.registry import _missing_required_tools_error
    task.adapter_options["required_tools"] = ["gmail_search"]
    assert _missing_required_tools_error(task) == ""
    assert set(t.exposed_tools(readonly=True)) == {"gmail_search"}
    assert "gmail_search" in t.exposed_tools()
    assert MUTATING_DEV_TOOLS.isdisjoint(t.exposed_tools(readonly=True))
    # Other harnesses also keep the Decisions MCP, filtered to read-only tools.
    claude = " ".join(_backend("ClaudeCodeBackend")._build_command("claude", task))
    assert "dev_agent_mcp" in claude
    assert "DECISIONS_DEV_TOOLS_READONLY" in " ".join(_backend("CodexBackend")._build_command("codex", task))
    from distr.core.project_cli_backends.registry import _cursor_dev_mcp_remove
    state = _cursor_dev_mcp_install(task)
    try:
        assert state is not None
    finally:
        _cursor_dev_mcp_remove(state)


@pytest.mark.parametrize("name", sorted(MUTATING_DEV_TOOLS))
def test_read_only_dispatch_rejects_mutating_tools(name, monkeypatch):
    monkeypatch.setenv(t._READONLY_ENV, "1")
    monkeypatch.setitem(t.DISPATCH, name, lambda **_: pytest.fail("mutating tool ran"))
    assert not t.call_tool(name, {})["ok"]


def test_read_only_bridge_exposes_and_dispatches_only_gmail(monkeypatch):
    monkeypatch.setenv("DECISIONS_DEV_AGENT_TOOLS", "1")
    monkeypatch.setenv(t._READONLY_ENV, "1")
    monkeypatch.setitem(t.DISPATCH, "gmail_search", lambda **_: {"ok": True})
    assert {spec["name"] for spec in bridge.list_specs()} == {"gmail_search"}
    assert bridge.run_tool("gmail_search", {"query": "is:unread"})["ok"]
    assert not bridge.run_tool("files", {})["ok"]


def test_writable_development_turn_resets_inherited_read_only_env(monkeypatch):
    from distr.core.project_cli_backends.registry import _dev_tool_env
    monkeypatch.setenv(t._READONLY_ENV, "1")
    assert _dev_tool_env(_task(origin="development"))[t._READONLY_ENV] == "0"


@pytest.mark.parametrize("option", ["disable_tools", "disable_dev_agent_tools", "proposal_only"])
def test_required_gmail_tool_rejects_disabled_exposure(option):
    from distr.core.project_cli_backends.registry import _missing_required_tools_error
    task = _task(origin="development", adapter_options={option: True, "read_only_expected": True, "required_tools": ["gmail_search"]})
    assert _missing_required_tools_error(task) == "Required tool gmail_search was not available in this session."


def test_pi_extension_registers_extra_tools_generically():
    src = (Path(t.__file__).parents[1] / "project_cli_backends/pi_extensions/dev_media_tools.ts").read_text()
    assert '"schemas"' in src and "Type.Unsafe" in src


