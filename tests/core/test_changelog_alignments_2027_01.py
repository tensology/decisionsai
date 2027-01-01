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

