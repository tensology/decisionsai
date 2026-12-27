"""Unit tests for unified sound generation, Cutroom sound gen, dev_agent_tools, and MCP media registry."""

from __future__ import annotations

from pathlib import Path
import shutil

import pytest

from distr.core.media.sound_providers import (
    COST_TIER_AGGREGATOR,
    COST_TIER_FREE,
    COST_TIER_PREMIUM,
    SOUND_MODEL_CATALOG,
    SoundGenerationRequest,
    generate_sound,
    list_sound_models,
    resolve_sound_provider,
)
from distr.core.planning.cutroom_sound_gen import generate_cutroom_sound
from distr.core.planning.gen_models import GEN_MODEL_CATALOG
from distr.core.workflow import dev_agent_tools
from distr.core.mcp_server.tools import checked_registry


def test_sound_catalog_covers_full_supply_chain():
    providers = {row["provider"] for row in SOUND_MODEL_CATALOG}
    assert {"kie", "pixazo", "fal", "gemini", "elevenlabs", "assemblyai", "suno", "local"} <= providers
    suno = next(r for r in SOUND_MODEL_CATALOG if r["provider"] == "suno")
    assert suno["cost_tier"] == COST_TIER_PREMIUM
    kie_suno = next(r for r in SOUND_MODEL_CATALOG if r["id"] == "kie:suno-v4-5")
    assert kie_suno["cost_tier"] == COST_TIER_AGGREGATOR


def test_gen_model_catalog_includes_sound_and_video_vendors():
    ids = {row["id"] for row in GEN_MODEL_CATALOG}
    for expected in (
        "kie:suno-v4-5",
        "pixazo:music-gen",
        "gemini:lyria-002",
        "suno:chirp-v4-5",
        "kie:elevenlabs-sfx",
        "elevenlabs:sound-effects-v2",
        "fal:stable-audio",
        "assemblyai:assemblyai-tts-1-1",
        "local:ffmpeg-sfx",
        "kling:kling-v2-6",
        "fal:veo-3-fast",
        "higgsfield:dop-turbo",
    ):
        assert expected in ids


def test_resolve_sound_provider_prefers_aggregator_over_premium():
    cfg = {"kie_key": "k-test", "suno_key": "s-test"}
    picked = resolve_sound_provider("music", settings=cfg)
    assert picked["provider"] == "kie"
    assert picked["cost_tier"] == COST_TIER_AGGREGATOR


def test_resolve_sound_provider_falls_back_to_local_when_no_keys():
    picked = resolve_sound_provider("sfx", settings={})
    assert picked["provider"] == "local"
    assert picked["cost_tier"] == COST_TIER_FREE


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required for local procedural SFX")
def test_generate_sound_local_ffmpeg_and_cutroom(tmp_path: Path):
    out_wav = tmp_path / "ui_chime.wav"
    res = generate_sound(
        SoundGenerationRequest(
            prompt="soft UI chime notification",
            kind="sfx",
            duration_sec=1.0,
            provider="local",
            output_path=out_wav,
            normalize_lufs=None,
        ),
        settings={},
    )
    assert res.ok is True
    assert res.provider == "local"
    assert out_wav.is_file() and out_wav.stat().st_size > 0

    cut = generate_cutroom_sound(
        tmp_path,
        prompt="ambient ocean swell",
        kind="sfx",
        duration_sec=1.0,
        provider="local",
        filename="ocean_bed",
        normalize_lufs=None,
        settings={},
    )
    assert cut["ok"] is True
    assert cut["media_rel_path"].startswith("audio/")
    assert Path(cut["path"]).is_file()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required for local procedural SFX")
def test_dev_agent_tools_sound_generate_and_path_guard(tmp_path: Path):
    exposed = dev_agent_tools.exposed_tools(readonly=False)
    assert "sound_generate" in exposed
    assert "voiceover_generate" in exposed

    # Path traversal outside project folder must be blocked
    blocked = dev_agent_tools.sound_generate(
        prompt="click",
        output_dir="../../outside",
        project_folder=str(tmp_path),
    )
    assert blocked["ok"] is False
    assert "inside the project folder" in blocked["summary"]

    # Valid relative project folder succeeds with local fallback
    ok = dev_agent_tools.sound_generate(
        prompt="ui click",
        kind="sfx",
        duration_sec=0.8,
        provider="local",
        output_dir="public/audio",
        project_folder=str(tmp_path),
    )
    assert ok["ok"] is True
    assert ok["artifacts"] and Path(ok["artifacts"][0]["path"]).is_file()


def test_mcp_registry_validates_with_media_tools():
    reg = checked_registry()
    if reg is not None:
        for name in (
            "decisions_media_status",
            "decisions_image_generate",
            "decisions_video_generate",
            "decisions_sound_generate",
            "decisions_voiceover_generate",
        ):
            assert name in reg.tools


def test_leaderboard_categories_for_tool_calling_video_image_and_music():
    from distr.core.services.llm_benchmark_service import build_llm_benchmark_payload

    for cat in ("video", "image", "music"):
        payload = build_llm_benchmark_payload(llm_type="conversational", provider="", model="", category=cat)
        assert payload["category"] == cat
        assert payload["is_media_category"] is True
        assert len(payload["leaderboard"]) >= 6
        assert len(payload["use_cases"]) == 3
        first = payload["leaderboard"][0]
        assert first["performance_score"] > 0
        assert first["metrics"]["cost_per_attempt_usd"] is not None
        assert first["metrics"]["latency_first_chunk_s"] > 0

    tool_payload = build_llm_benchmark_payload(llm_type="conversational", provider="", model="", category="tool_calling")
    assert tool_payload["category"] == "tool_calling"
    assert tool_payload["is_media_category"] is False

