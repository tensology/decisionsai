"""Tests for December 2026 agent methodologies: prefix-cache discipline, visual receipts, keep-awake, Agent Trace, delegation, and native resume."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from distr.core.agent.services.llm.mixins.context_prompt import ContextPromptMixin
from distr.core.agent.services.llm.prompt import build_tools_description
from distr.core.agent_trace import load_agent_traces, record_agent_trace
from distr.core.keep_awake import KeepAwakeManager
from distr.core.project_cli_backends.registry.runner import build_native_resume_command
from distr.core.visual_receipts import package_visual_receipt, visual_receipt_media_paths
from distr.core.workflow.dev_agent_tools import exposed_tools
from distr.core.workflow.dev_delegate_tools import MAX_DELEGATION_DEPTH, delegate_task


def test_prefix_cache_splits_static_and_dynamic_and_sorts_tools():
    class DummyPromptHost(ContextPromptMixin):
        _persona = "You are DecisionsAI."
        _username = "the owner"

        def _get_provider_name(self):
            return "Anthropic"

        def _build_system_prompt_template(self, **_kwargs):
            return "STATIC SYSTEM INSTRUCTIONS"

        def get_session_reflection(self):
            return "DYNAMIC REFLECTION TURN 4"

        def _injected_context_prompt(self, chat_id=None):
            return "DYNAMIC NOTE"

    host = DummyPromptHost()
    msg = host._build_system_message(chat_id=None, include_live_context=False)
    assert msg["static_prefix"].startswith("You are DecisionsAI.")
    assert "STATIC SYSTEM INSTRUCTIONS" in msg["static_prefix"]
    assert "DYNAMIC REFLECTION TURN 4" not in msg["static_prefix"]
    assert "DYNAMIC REFLECTION TURN 4" in msg["dynamic_suffix"]
    assert "DYNAMIC NOTE" in msg["dynamic_suffix"]
    assert msg["content"] == f"{msg['static_prefix']}\n\n{msg['dynamic_suffix']}"

    t_z = SimpleNamespace(name="zeta_tool", description="Zeta tool.")
    t_a = SimpleNamespace(name="alpha_tool", description="Alpha tool.")
    desc_1 = build_tools_description([t_z, t_a])
    desc_2 = build_tools_description([t_a, t_z])
    assert desc_1 == desc_2
    assert desc_1.index("alpha_tool") < desc_1.index("zeta_tool")


def test_visual_verification_receipt_packaging_and_media_paths(tmp_path: Path):
    shot = tmp_path / "desktop.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake-png")
    vid = tmp_path / "walkthrough.webm"
    vid.write_bytes(b"fake-webm-bytes")

    receipt = package_visual_receipt(
        url="http://127.0.0.1:8000",
        project_folder=tmp_path,
        screenshot_paths=[shot],
        video_path=vid,
        run_id=42,
    )
    assert receipt.ok is True
    assert len(receipt.screenshots) == 1
    assert receipt.video_path.endswith("walkthrough.webm")
    assert Path(receipt.output_dir, "receipt.json").is_file()

    media = visual_receipt_media_paths(receipt)
    assert [m["kind"] for m in media] == ["image", "video"]
    assert "visual_verify" in exposed_tools()
    assert "delegate_task" in exposed_tools()


def test_keep_awake_manager_refcounts_and_releases():
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    popen = MagicMock(return_value=fake_proc)

    mgr = KeepAwakeManager(
        platform_name="darwin",
        which_fn=lambda name: "/usr/bin/caffeinate" if name == "caffeinate" else None,
        popen_fn=popen,
    )
    assert mgr.acquire("run-1") is True
    assert mgr.acquire("run-2") is True
    assert popen.call_count == 1
    assert mgr.active_leases == 2

    mgr.release("run-1")
    fake_proc.terminate.assert_not_called()
    assert mgr.active_leases == 1

    mgr.release("run-2")
    fake_proc.terminate.assert_called_once()
    assert mgr.active_leases == 0


def test_agent_trace_append_only_redacts_secrets_and_filters(tmp_path: Path):
    r1 = record_agent_trace(
        project_folder=tmp_path,
        harness="codex",
        model="gpt-6.2-sol",
        prompt="Use token sk-abcdefghijkl123456 to debug",
        success=True,
        output="All green",
        usage={"input": 500, "output": 120},
        run_id=101,
    )
    r2 = record_agent_trace(
        project_folder=tmp_path,
        harness="pi",
        model="claude-sonnet-5-5",
        prompt="Inspect tests",
        success=False,
        error="pytest failed",
        run_id=102,
    )
    assert r1 is not None and r2 is not None
    assert "sk-abcdefghijkl123456" not in r1["prompt"]

    all_traces = load_agent_traces(tmp_path)
    assert len(all_traces) == 2
    codex_only = load_agent_traces(tmp_path, harness="codex")
    assert len(codex_only) == 1
    assert codex_only[0]["model"] == "gpt-6.2-sol"


def test_delegate_task_guardrails_and_native_resume_commands(monkeypatch):
    # Antigravity ToS guardrail
    blocked = delegate_task("Review PR", "antigravity")
    assert blocked["ok"] is False
    assert "Antigravity ToS" in blocked["summary"]

    # Depth guard
    monkeypatch.setenv("DECISIONS_DELEGATION_DEPTH", str(MAX_DELEGATION_DEPTH))
    too_deep = delegate_task("Review PR", "codex")
    assert too_deep["ok"] is False
    assert "depth limit" in too_deep["summary"]
    monkeypatch.delenv("DECISIONS_DELEGATION_DEPTH", raising=False)

    # Happy path with mock runner
    async def fake_runner(**kwargs):
        return SimpleNamespace(success=True, output=f"ran on {kwargs['backend_id_override']}", error="", execution_session_id=77)

    ok_res = delegate_task("Run lint", "codex", model="gpt-6.2-sol", read_only=True, _runner=fake_runner)
    assert ok_res["ok"] is True
    assert ok_res["summary"] == "ran on codex"
    assert ok_res["execution_session_id"] == 77

    # Native resume commands across harnesses
    assert build_native_resume_command("claude_code", "claude", "sess-1")[:3] == ["claude", "--resume", "sess-1"]
    assert build_native_resume_command("codex", "codex", "sess-2")[:4] == ["codex", "exec", "resume", "sess-2"]
    assert "--resume" in build_native_resume_command("cursor", "cursor-agent", "sess-3")
    assert build_native_resume_command("opencode", "opencode", "sess-4")[:4] == ["opencode", "run", "--session", "sess-4"]
    assert "--session-id" in build_native_resume_command("pi", "pi", "sess-5")
    assert "--resume" in build_native_resume_command("antigravity", "agy", "sess-6")

    with pytest.raises(ValueError):
        build_native_resume_command("unknown_cli", "x", "sess-7")
