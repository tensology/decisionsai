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
