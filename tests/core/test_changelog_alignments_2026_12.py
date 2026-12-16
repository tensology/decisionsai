"""Regression tests for December 2026 provider, CLI harness, and MCP changelog alignments."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, text

from distr.core.agent.constants import DEFAULT_ASSEMBLYAI_MODEL, DEFAULT_MODELS
from distr.core.agent.services.llm.image_utils import check_vision_model_support
from distr.core.agent.services.llm.providers.anthropic import AnthropicLLMService, convert_tools_to_anthropic_format
from distr.core.agent.services.llm.providers.gemini import GeminiLLMService
from distr.core.agent.services.llm.providers.groq import GroqLLMService
from distr.core.agent.services.llm.providers.kilocode import KiloCodeLLMService
from distr.core.agent.services.llm.providers.openai import OpenAILLMService
from distr.core.agent.services.tts.elevenlabs_config import VALID_ELEVENLABS_TTS_MODELS
from distr.core.agent.services.tts.fishaudio_config import VALID_FISHAUDIO_TTS_MODELS
from distr.core.cost_ledger.schema import ensure_tables
from distr.core.cost_ledger.service import record_usage
from distr.core.llm_factory import is_openai_model
from distr.core.mcp.adapter import _format_mcp_result
from distr.core.mcp.config import last_mcp_config_error, load_mcp_config, parse_config_dict
from distr.core.mcp.jsonrpc_stdio import PROTOCOL_VERSION, STATELESS_PROTOCOL_VERSION
from distr.core.openai_s2s import completions_model_for_chat, is_openai_s2s_model
from distr.core.project_cli_backends.base import ProjectTask
from distr.core.project_cli_backends.registry import get_backend, normalize_backend_id
from distr.core.project_cli_backends.registry.backends import (
    AntigravityBackend,
    CodexBackend,
    WarpAgentBackend,
)


def test_codex_backend_passes_trust_and_reasoning_summary():
    backend = CodexBackend()
    task = ProjectTask(
        project_id=1,
        project_name="Demo",
        folder="/tmp",
        instruction="Check tests",
        model="gpt-6.2-sol",
        codex_reasoning_effort="medium",
        codex_reasoning_summary="concise",
    )
    cmd = backend._build_command("/usr/local/bin/codex", task)
    assert "--trust" in cmd
    assert 'model_reasoning_effort="medium"' in cmd
    assert 'model_reasoning_summary="concise"' in cmd


def test_antigravity_and_warp_backends_registered():
    assert normalize_backend_id("agy") == "antigravity"
    assert normalize_backend_id("antigravity_cli") == "antigravity"
    assert normalize_backend_id("oz") == "warp"
    assert normalize_backend_id("warp_agent") == "warp"

    agy = get_backend("antigravity")
    warp = get_backend("warp")
    assert isinstance(agy, AntigravityBackend)
    assert isinstance(warp, WarpAgentBackend)

    task = ProjectTask(project_id=1, project_name="Demo", folder="/tmp", instruction="Run check", model="gemini-4-neon")
    agy_cmd = agy._build_command("/usr/local/bin/agy", task)
    assert agy_cmd == [
        "/usr/local/bin/agy",
        "--output-format",
        "stream-json",
        "--model",
        "gemini-4-neon",
        "--print",
        "Run check",
    ]
    warp_cmd = warp._build_command("/usr/local/bin/oz", task)
    assert warp_cmd == [
        "/usr/local/bin/oz",
        "agent",
        "run",
        "--model",
        "gemini-4-neon",
        "--prompt",
        "Run check",
    ]


def test_provider_defaults_and_model_classifiers_updated():
    assert DEFAULT_MODELS["openai"] == "gpt-6.2-sol"
    assert DEFAULT_MODELS["anthropic"] == "claude-sonnet-5-5"
    assert DEFAULT_MODELS["groq"] == "qwen/qwen3.8-27b"
    assert DEFAULT_MODELS["gemini"] == "gemini-3.8-flash"
    assert DEFAULT_MODELS["kilocode"] == "anthropic/claude-sonnet-5.5"

    assert OpenAILLMService.DEFAULT_MODEL == "gpt-6.2-sol"
    assert AnthropicLLMService.DEFAULT_MODEL == "claude-sonnet-5-5"
    assert GroqLLMService.DEFAULT_MODEL == "qwen/qwen3.8-27b"
    assert GeminiLLMService.DEFAULT_MODEL == "gemini-3.8-flash"
    assert KiloCodeLLMService.DEFAULT_MODEL == "anthropic/claude-sonnet-5.5"

    assert is_openai_model("gpt-6.2-sol")
    assert is_openai_model("astra-preview")
    assert is_openai_model("o5-mini")
    assert is_openai_s2s_model("gpt-live-1.1")
    assert completions_model_for_chat("gpt-live-1.1", None) == "gpt-6.2-sol"

    assert check_vision_model_support("gpt-6.2-sol", "openai")
    assert check_vision_model_support("claude-sonnet-5-5", "anthropic")
    assert check_vision_model_support("gemma-4:12b", "ollama")

    assert "s3-pro" in VALID_FISHAUDIO_TTS_MODELS
    assert "eleven_v4" in VALID_ELEVENLABS_TTS_MODELS
    assert "eleven_v4_turbo" in VALID_ELEVENLABS_TTS_MODELS
    assert DEFAULT_ASSEMBLYAI_MODEL == "assemblyai-stt-3.7"


def test_anthropic_strips_foreign_thinking_blocks_and_uses_pydantic_v2():
    svc = object.__new__(AnthropicLLMService)
    svc._messages = [
        {"role": "user", "content": "Hello"},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "secret chain"},
                {"type": "redacted_thinking", "data": "xyz"},
                {"type": "text", "text": "Hi there!"},
            ],
        },
    ]
    msgs = svc._build_anthropic_messages()
    assert msgs == [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": [{"type": "text", "text": "Hi there!"}]},
    ]

    fake_schema = MagicMock()
    fake_schema.model_json_schema.return_value = {"properties": {"q": {"type": "string"}}, "required": ["q"]}
    fake_tool = MagicMock(name="search", description="Search", args_schema=fake_schema)
    fake_tool.name = "search"
    converted = convert_tools_to_anthropic_format([fake_tool])
    assert converted[0]["input_schema"]["required"] == ["q"]
    fake_schema.model_json_schema.assert_called_once()


def test_cost_ledger_records_cache_and_reasoning_tokens():
    mem_engine = create_engine("sqlite:///:memory:")
    ensure_tables(bind=mem_engine)
    row = record_usage(
        provider="openai",
        model="gpt-6.2-sol",
        tokens_in=1000,
        tokens_out=250,
        metadata={"usage": {"cacheRead": 600, "cacheWrite": 100, "reasoningOutput": 80}},
        settings={"cost_ledger_enabled": True},
        bind=mem_engine,
    )
    assert row is not None
    assert row["cache_read_tokens"] == 600
    assert row["cache_write_tokens"] == 100
    assert row["reasoning_tokens"] == 80
    with mem_engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(cost_ledger_entries)")).fetchall()}
    assert {"cache_read_tokens", "cache_write_tokens", "reasoning_tokens"} <= cols


def test_mcp_protocol_config_diagnostics_and_image_saving(tmp_path: Path):
    assert PROTOCOL_VERSION == "2025-06-18"
    assert STATELESS_PROTOCOL_VERSION == "2026-07-28"

    doc = parse_config_dict(
        {
            "servers": [
                {
                    "name": "stateless-remote",
                    "transport": "streamable_http",
                    "url": "https://example.test/mcp",
                    "protocol": "2026-07-28",
                }
            ]
        }
    )
    assert len(doc.servers) == 1
    assert doc.servers[0].transport == "streamable_http"
    assert doc.servers[0].protocol == "2026-07-28"

    bad_cfg = tmp_path / "mcp_config.json"
    bad_cfg.write_text('{\n  "servers": [\n', encoding="utf-8")
    loaded = load_mcp_config(bad_cfg)
    assert loaded.servers == ()
    err = last_mcp_config_error()
    assert err is not None
    assert err["lineno"] is not None
    assert err["colno"] is not None

    tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
    with patch("distr.core.paths.MODELS_DIR", str(tmp_path)):
        formatted = _format_mcp_result(
            {"content": [{"type": "image", "mimeType": "image/png", "data": tiny_png}]}
        )
    assert "[MCP image (image/png," in formatted
    assert tiny_png not in formatted
    assert "mcp_image_" in formatted


def test_dec15_cli_harness_and_provider_alignments(tmp_path: Path):
    from distr.core.agent.constants import VALID_ASSEMBLYAI_MODELS
    from distr.core.agent.services.rag.indexing import LlamaIndexRAGService
    from distr.core.agent.services.tts.fishaudio_config import resolve_fishaudio_tts_model
    from distr.core.agent.tools.vision.vision_api import openai_token_limit_param
    from distr.core.cost_ledger.pricing import estimate_provider_cost_usd, rates_for
    from distr.core.project_cli_backends.catalog_probe import CLI_BACKEND_IDS, backend_probe_commands
    from distr.core.project_cli_backends.registry.backends import (
        ClineBackend,
        HermesAgentBackend,
        OpenCodeBackend,
        PiBackend,
    )
    from distr.core.services.context_window import context_window_for_model
    from distr.core.turn_runtime.openai_compatible import OpenAICompatibleModelAdapter

    # 1. CLI harnesses: Pi package, Hermes -q, OpenCode --dir on auto, Cline --cwd, Codex --trust gate
    assert "@earendil-works/pi-coding-agent" in PiBackend.setup_instructions
    task = ProjectTask(project_id=1, project_name="Demo", folder="/tmp/demo", instruction="Run checks", model="auto")
    hermes_cmd = HermesAgentBackend()._build_command("/usr/local/bin/hermes", task)
    assert hermes_cmd[-2:] == ["-q", "Run checks"]
    opencode_cmd = OpenCodeBackend()._build_command("/usr/local/bin/opencode", task)
    assert "--dir" in opencode_cmd and "/tmp/demo" in opencode_cmd
    cline_cmd = ClineBackend()._build_command("/usr/local/bin/cline", task)
    assert "--cwd" in cline_cmd and "/tmp/demo" in cline_cmd

    fake_old_codex = tmp_path / "codex"
    fake_old_codex.write_text("#!/bin/sh\necho 'usage: codex exec [--json]'\n", encoding="utf-8")
    fake_old_codex.chmod(0o755)
    CodexBackend._TRUST_FLAG_CACHE.pop(str(fake_old_codex), None)
    old_cmd = CodexBackend()._build_command(str(fake_old_codex), task)
    assert "--trust" not in old_cmd

    # 2. Catalog probe includes antigravity, warp, hermes_agent
    for bid in ("antigravity", "warp", "hermes_agent"):
        assert bid in CLI_BACKEND_IDS
        assert backend_probe_commands(bid, None)

    # 3. GPT-6 / O5 / Astra / Claude-5 / Gemini-4 token param, RAG validator, context window
    assert OpenAICompatibleModelAdapter._token_parameter("gpt-6.2-sol")[0] == "max_completion_tokens"
    assert OpenAICompatibleModelAdapter._token_parameter("astra-preview")[0] == "max_completion_tokens"
    assert openai_token_limit_param("gpt-6.3-astra") == "max_completion_tokens"
    assert openai_token_limit_param("o5-mini") == "max_completion_tokens"
    rag = object.__new__(LlamaIndexRAGService)
    assert rag._validate_openai_model("gpt-6.2-sol")
    assert rag._validate_openai_model("astra-preview")
    assert rag._validate_openai_model("o5-mini")
    assert context_window_for_model("openai", "gpt-6.2-sol") >= 1_000_000
    assert context_window_for_model("anthropic", "claude-sonnet-5-5") >= 1_000_000
    assert context_window_for_model("gemini", "gemini-4-neon") >= 2_000_000

    # 4. AssemblyAI, Fish Audio s1 migration, Cost Ledger provider & cache rates
    assert "assemblyai-stt-3.7" in VALID_ASSEMBLYAI_MODELS
    assert "assemblyai-stt-3.7-realtime-agent" in VALID_ASSEMBLYAI_MODELS
    assert resolve_fishaudio_tts_model("s1") == "s3-pro"
    assert "s1" not in VALID_FISHAUDIO_TTS_MODELS
    assert rates_for("deepseek")["input"] < 1.0
    assert rates_for("gemini")["input"] < 1.0
    cached_cost = estimate_provider_cost_usd(
        provider="anthropic",
        tokens_in=0,
        tokens_out=0,
        cache_read_tokens=1_000_000,
    )
    assert cached_cost == 0.3

    # 5. Composio MCP config uses streamable_http
    mcp_doc = json.loads(Path("models/mcp_config.json").read_text(encoding="utf-8"))
    composio = next(s for s in mcp_doc["servers"] if s["name"] == "composio")
    assert composio["transport"] == "streamable_http"
