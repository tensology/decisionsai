"""Regression tests for January 2027 changelog and API alignment fixes (Phases 1 & 2)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from distr.core.agent.services.llm.providers.anthropic import AnthropicLLMService
from distr.core.agent.services.stt.assemblyai import AssemblyAISTTService
from distr.core.agent.services.tts.fishaudio_config import (
    DEFAULT_FISHAUDIO_TTS_MODEL,
    VALID_FISHAUDIO_TTS_MODELS,
    resolve_fishaudio_tts_model,
)
from distr.core.chat_title_auto import _lightweight_title_models
from distr.core.cost_ledger.pricing import estimate_provider_cost_usd
from distr.core.initiative.service.helpers import _litellm_model
from distr.core.mempalace.installer import PINNED_VERSION as MEMPALACE_PINNED_VERSION
from distr.core.planning.cutroom_edit import voice_preview_with_provider
from distr.core.project_cli_backends.catalog_probe import ANTIGRAVITY_FALLBACK_MODELS
from distr.core.provider_failover import PREFERRED_BACKUP_MODELS
from distr.core.turn_runtime.openai_compatible import _PROVIDERS as TURN_RUNTIME_PROVIDERS
from distr.core.workflow_agent import WorkflowAgent


def test_cutroom_retires_openai_tts_and_resolves_elevenlabs_model():
    with patch("distr.core.settings.load_settings_from_db", return_value={"openai_key": "sk-test"}):
        with pytest.raises(ValueError, match="retired as of January 6, 2027"):
            voice_preview_with_provider("Hello", 3.0, provider="openai")

    settings_src = Path("distr/core/settings.py").read_text(encoding="utf-8")
    assert "'openai_tts_model': ''" in settings_src
    assert "'openai_tts_model': 'tts-1'" not in settings_src


def test_fishaudio_defaults_to_s3_pro_free_while_preserving_legacy():
    assert DEFAULT_FISHAUDIO_TTS_MODEL == "s3-pro-free"
    settings_src = Path("distr/core/settings.py").read_text(encoding="utf-8")
    assert "'fishaudio_tts_model': 's3-pro-free'" in settings_src
    assert "s3-pro-free" in VALID_FISHAUDIO_TTS_MODELS
    assert resolve_fishaudio_tts_model(None) == "s3-pro-free"
    assert resolve_fishaudio_tts_model("s2.1-pro-free") == "s2.1-pro-free"
    assert resolve_fishaudio_tts_model("s1") == "s3-pro"


def test_retired_openai_groq_anthropic_fallbacks_replaced():
    models = _lightweight_title_models({
        "openai_enabled": True,
        "openai_key": "sk-test",
        "groq_enabled": True,
        "groq_key": "gsk-test",
        "ollama_url": "",
    })
    assert ("openai", "gpt-6.1-luna") in models
    assert ("groq", "qwen/qwen3.8-27b") in models
    assert not any(m == "gpt-4o-mini" or m == "llama-3.1-8b-instant" for _, m in models)

    assert _litellm_model("openai", "", {}) == "gpt-6.1-luna"
    assert _litellm_model("anthropic", "", {}) == "claude-sonnet-5-5"
    assert _litellm_model("groq", "", {}) == "groq/qwen/qwen3.8-27b"
    assert _litellm_model("openrouter", "", {}) == "openrouter/deepseek/deepseek-v4.1-flash-1214"
    assert _litellm_model("gemini", "", {}) == "gemini/gemini-3.8-flash"

    assert "llama-3.3-70b-versatile" not in PREFERRED_BACKUP_MODELS["groq"]
    assert "gpt-5.4-nano" not in PREFERRED_BACKUP_MODELS["openai"]


def test_workflow_agent_uses_max_completion_tokens_for_gpt6_o5_astra():
    for model in ("gpt-6.2-sol", "gpt-6.1-luna", "o5-mini", "astra-preview", "gpt-5.4"):
        assert WorkflowAgent._uses_max_completion_tokens(model)
    assert not WorkflowAgent._uses_max_completion_tokens("gpt-4o")


def test_anthropic_welcome_greeting_omits_temperature_and_pricing_uses_1h_ttl(monkeypatch):
    svc = object.__new__(AnthropicLLMService)
    svc._model_name = "claude-sonnet-5-5"
    captured = {}

    async def _fake_create(**kwargs):
        captured.update(kwargs)
        msg = MagicMock()
        msg.content = [MagicMock(text="Welcome back.")]
        return msg

    svc.client = MagicMock()
    svc.client.messages.create = AsyncMock(side_effect=_fake_create)
    result = asyncio.run(svc._generate_welcome_greeting("Say hi"))
    assert result == "Welcome back."
    assert "temperature" not in captured

    monkeypatch.delenv("DECISIONSAI_ANTHROPIC_CACHE_TTL", raising=False)
    # Anthropic input rate = $3.00/1M; 1h cache write = 2.0x = $6.00/1M; 5m = 1.25x = $3.75/1M
    assert estimate_provider_cost_usd(provider="anthropic", tokens_in=0, tokens_out=0, cache_write_tokens=1_000_000) == 6.0
    assert (
        estimate_provider_cost_usd(
            provider="anthropic",
            tokens_in=0,
            tokens_out=0,
            cache_write_tokens=1_000_000,
            cache_write_ttl="5m",
        )
        == 3.75
    )


def test_assemblyai_remaps_retiring_universal_streaming_models():
    svc = object.__new__(AssemblyAISTTService)
    svc.speech_model = "universal-3-5-pro"
    params = svc._streaming_parameters()
    assert params.speech_model == "assemblyai-stt-3.7-realtime-agent"


def test_phase2_mcp_protocol_kilocode_gateway_sidecars_and_antigravity_catalog():
    mcp_doc = json.loads(Path("models/mcp_config.json").read_text(encoding="utf-8"))
    composio = next(s for s in mcp_doc["servers"] if s["name"] == "composio")
    assert composio["transport"] == "streamable_http"
    assert composio["protocol"] == "2026-07-28"

    assert TURN_RUNTIME_PROVIDERS["kilocode"][1] == "https://ai-gateway.kilo.ai/api/v1"
    assert MEMPALACE_PINNED_VERSION == "3.12.1"
    assert "headroom-ai[mcp]==0.47.0" in Path("requirements.txt").read_text(encoding="utf-8")

    antigravity_ids = {mid for mid, _ in ANTIGRAVITY_FALLBACK_MODELS}
    assert "claude-opus-5-6-high" in antigravity_ids
    assert "claude-sonnet-5-6-high" in antigravity_ids


def test_file_metadata_probe_content_false_never_opens_audio_or_image(tmp_path: Path):
    from distr.core.files.metadata import get_file_metadata

    audio = tmp_path / "meeting.m4a"
    audio.write_bytes(b"fake-audio")
    with patch("builtins.open", side_effect=AssertionError("should not open")):
        meta = get_file_metadata(str(audio), probe_content=False)
    assert meta["size"] == 10
    assert meta["audio_info"] is None


def test_phase3_reasoning_effort_forwarding_and_gemini_minimal_guard():
    from distr.core.turn_runtime.model_registry import create_native_model_adapter
    from distr.core.turn_runtime.openai_compatible import OpenAICompatibleModelAdapter

    captured_kwargs = {}

    class _FakeCompletions:
        def create(self, **kwargs):
            captured_kwargs.update(kwargs)
            return []

    class _FakeClient:
        chat = type("Chat", (), {"completions": _FakeCompletions()})()

    adapter = create_native_model_adapter(
        provider="gemini",
        model="gemini-4-carbon",
        settings={"gemini_key": "test-key"},
        client=_FakeClient(),
        reasoning_effort="minimal",
    )
    inner = adapter.adapter
    assert isinstance(inner, OpenAICompatibleModelAdapter)
    assert inner.reasoning_effort == "minimal"
    inner._complete_sync([{"role": "user", "content": "hi"}], [], None)
    assert captured_kwargs["reasoning_effort"] == "low"

    assert OpenAICompatibleModelAdapter._resolve_reasoning_effort("gemini", "gemini-helium", "minimal") == "minimal"
    assert OpenAICompatibleModelAdapter._resolve_reasoning_effort("openai", "gpt-6", "high") == "high"
    assert OpenAICompatibleModelAdapter._resolve_reasoning_effort("ollama", "qwen4", "high") is None


def test_phase3_mcp_sep2243_header_and_sep2549_list_caching():
    from distr.core.mcp.client import MCPServerSession
    from distr.core.mcp.config import MCPServerConfig
    from distr.core.mcp.streamable_sdk import StreamableSdkSession

    sess = StreamableSdkSession("https://connect.composio.dev/mcp", headers={"Authorization": "Bearer x"}, protocol="2026-07-28")
    assert sess._headers["MCP-Protocol-Version"] == "2026-07-28"

    calls = {"n": 0}

    class _FakeStreamable:
        def list_tools(self, *, timeout=60.0):
            calls["n"] += 1
            return {
                "tools": [{"name": "search", "description": "Search"}],
                "_meta": {"ttlMs": 60000, "cacheScope": "session"},
            }

    cfg = MCPServerConfig(name="composio", transport="streamable_http", url="https://connect.composio.dev/mcp")
    conn = MCPServerSession(cfg)
    conn._streamable = _FakeStreamable()

    first = conn.list_tools()
    second = conn.list_tools()
    assert len(first) == 1 and first[0]["name"] == "search"
    assert second == first
    assert calls["n"] == 1

    conn._mark_dead()
    assert conn._tools_cache is None


def test_phase3_claude_code_add_dir_and_sonnet56_thinking_guard(tmp_path):
    from distr.core.project_cli_backends.registry.backends import ClaudeCodeBackend
    from distr.core.project_cli_backends.base import ProjectTask

    backend = ClaudeCodeBackend()
    extra = str(tmp_path / "shared-lib")
    task = ProjectTask(
        project_id=1,
        project_name="Demo",
        folder=str(tmp_path),
        instruction="check repo",
        model="claude-sonnet-5-6",
        adapter_options={"add_dirs": [extra]},
    )
    cmd = backend._build_command("/usr/local/bin/claude", task)
    assert "--add-dir" in cmd
    assert cmd[cmd.index("--add-dir") + 1] == extra
    assert cmd.index("--add-dir") < cmd.index("-p")

    cleaned = ClaudeCodeBackend.sanitize_extra_body_for_model(
        '{"thinking":{"type":"disabled"},"max_tokens":4096}',
        "claude-sonnet-5-6",
    )
    assert "thinking" not in cleaned
    assert "max_tokens" in cleaned

    unchanged = ClaudeCodeBackend.sanitize_extra_body_for_model(
        '{"thinking":{"type":"disabled"}}',
        "claude-opus-5-5",
    )
    assert "disabled" in unchanged


def test_phase3_openai_s2s_remap_shutdown_date_and_agent_trace_rfc010(tmp_path, monkeypatch):
    from distr.core.agent_trace import record_agent_trace
    from distr.core.openai_s2s import resolve_openai_s2s_model
    from distr.gui.utils import get_ollama_models

    assert resolve_openai_s2s_model("gpt-realtime") == "gpt-realtime-2.1"
    assert resolve_openai_s2s_model("gpt-realtime-1.5") == "gpt-realtime-2.1"
    assert resolve_openai_s2s_model("gpt-realtime-2.1") == "gpt-realtime-2.1"

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {"id": "gpt-6"},
                    {"id": "gpt-5.4-nano", "shutdown_date": "2027-04-01"},
                ]
            }

    monkeypatch.setattr(get_ollama_models.requests, "get", lambda *a, **kw: _FakeResp())
    models = get_ollama_models.get_openai_models("sk-test")
    by_id = {m["id"]: m for m in models}
    assert by_id["gpt-5.4-nano"]["shutdown_date"] == "2027-04-01"
    assert "shutdown_date" not in by_id["gpt-6"]

    rec = record_agent_trace(
        project_folder=tmp_path,
        harness="codex",
        model="gpt-6",
        prompt="update header",
        success=True,
        run_id=42,
        file_attributions=[
            {"path": "src/app.py", "ranges": [{"start_line": 10, "end_line": 22}]}
        ],
    )
    assert rec is not None
    assert rec["rfc_version"] == "0.1.0"
    assert rec["files"][0]["path"] == "src/app.py"
    assert rec["files"][0]["conversations"][0]["contributor"] == {"type": "ai", "model_id": "gpt-6"}
    assert rec["files"][0]["conversations"][0]["ranges"] == [{"start_line": 10, "end_line": 22}]


def test_phase4_google_workspace_mandate_transport_and_30d_retention(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from distr.core.agent.services.integrations import google_workspace as gw

    monkeypatch.delenv("DECISIONSAI_WORKSPACE_AGENT_TRANSPORT", raising=False)
    monkeypatch.delenv("GOOGLE_WORKSPACE_MCP_URL", raising=False)
    assert gw.resolve_workspace_agent_transport() == "rest"
    assert gw.warn_if_direct_workspace_rest("gmail/v1/messages", caller="agent") is True

    monkeypatch.setenv("GOOGLE_WORKSPACE_MCP_URL", "https://workspace.googleapis.com/mcp")
    assert gw.resolve_workspace_agent_transport() == "mcp"
    assert gw.warn_if_direct_workspace_rest("gmail/v1/messages", caller="agent") is False

    now = datetime(2027, 2, 15, tzinfo=timezone.utc)
    assert gw.is_within_workspace_retention(now - timedelta(days=29), now=now) is True
    assert gw.is_within_workspace_retention(now - timedelta(days=31), now=now) is False


def test_phase4_openai_responses_api_streaming_and_tool_calls():
    from distr.core.turn_runtime.openai_compatible import OpenAICompatibleModelAdapter

    captured = {}

    class _FakeResponses:
        def create(self, **kwargs):
            captured.update(kwargs)
            return [
                {"type": "response.output_text.delta", "delta": "Checking "},
                {"type": "response.output_text.delta", "delta": "status."},
                {
                    "type": "response.output_item.added",
                    "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read_file"},
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_1",
                    "delta": '{"path":"README.md"}',
                },
                {
                    "type": "response.completed",
                    "response": {"status": "completed", "usage": {"input_tokens": 120, "output_tokens": 45}},
                },
            ]

    class _FakeClient:
        responses = _FakeResponses()

    deltas = []
    adapter = OpenAICompatibleModelAdapter(
        provider="openai",
        model="gpt-6",
        settings={"openai_key": "sk-test"},
        client=_FakeClient(),
        reasoning_effort="high",
        use_responses_api=True,
    )
    resp = adapter._complete_sync(
        [{"role": "user", "content": "Inspect README"}],
        [{"type": "function", "function": {"name": "read_file", "description": "Read", "parameters": {"type": "object"}}}],
        deltas.append,
    )
    assert captured["reasoning"] == {"effort": "high"}
    assert captured["tools"][0]["name"] == "read_file"
    assert resp.text == "Checking status."
    assert deltas == ["Checking ", "status."]
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "read_file"
    assert resp.tool_calls[0].arguments == {"path": "README.md"}
    assert resp.finish_reason == "tool_calls"
    assert resp.usage["input_tokens"] == 120


def test_phase4_telegram_send_message_draft():
    import queue
    from distr.core.integrations.telegram.sender import TelegramSenderMixin

    class _FakeSender(TelegramSenderMixin):
        def __init__(self):
            self._message_queue = queue.Queue()
            self.telegram_user_id = 984897897
            self.chat_id = 984897897
            self.app_user_id = "user_1"

    sender = _FakeSender()
    ok = sender.send_telegram_draft("Working on the fix...", draft_id=7)
    assert ok is True
    queued = sender._message_queue.get_nowait()
    assert queued["type"] == "send_message_draft"
    assert queued["draft_id"] == 7
    assert queued["text"] == "Working on the fix..."
    assert queued["chat_id"] == 984897897
    assert sender.send_telegram_draft("bad id", draft_id=0) is False


def test_phase4_deepseek_harness_and_deepwiki_mcp(tmp_path):
    from distr.core.project_cli_backends.base import ProjectTask
    from distr.core.project_cli_backends.registry import get_backend, normalize_backend_id

    assert normalize_backend_id("dsh") == "deepseek_harness"
    backend = get_backend("deepseek_harness")
    assert backend is not None and backend.id == "deepseek_harness"
    task = ProjectTask(
        project_id=1,
        project_name="Demo",
        folder=str(tmp_path),
        instruction="summarize repo",
        model="deepseek-v4.1-flash-1214",
    )
    cmd = backend._build_command("/usr/local/bin/dsh", task)
    assert cmd == ["/usr/local/bin/dsh", "run", "--model", "deepseek-v4.1-flash-1214", "summarize repo"]

    repo_root = Path(__file__).resolve().parents[2]
    cfg = json.loads((repo_root / "models" / "mcp_config.json").read_text(encoding="utf-8"))
    by_name = {s["name"]: s for s in cfg["servers"]}
    assert "deepwiki" in by_name
    assert by_name["deepwiki"]["url"] == "https://mcp.deepwiki.com/mcp"
    assert by_name["deepwiki"]["protocol"] == "2026-07-28"
    assert by_name["deepwiki"]["enabled"] is False



