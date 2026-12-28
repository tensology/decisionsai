"""Tests for clause-first TTS flushing, unified prosody translation, Kokoro style blending, and barge-in fade-out."""

from __future__ import annotations

import numpy as np

from distr.core.agent.services.llm.text_utils import clean_text_for_tts
from distr.core.agent.services.tts.kokoro_timing import _resolve_style_vector
from distr.core.agent.services.tts.prosody import (
    has_prosody_tags,
    render_for_elevenlabs,
    render_for_fishaudio,
    render_for_kokoro,
    strip_prosody_tags,
)
from distr.core.agent.services.tts.sentence_split import extract_first_clause
from distr.core.agent.services.tts.tts_pipeline_mixin import (
    TTSPipelineMixin,
    apply_fade_out_pcm,
)


def test_extract_first_clause_flushes_on_comma_after_min_words() -> None:
    buf = "I checked your deployment logs, and the server is healthy"
    clause, tail = extract_first_clause(buf)
    assert clause == "I checked your deployment logs,"
    assert tail == "and the server is healthy"


def test_extract_first_clause_waits_for_unclosed_prosody_tag() -> None:
    buf = "I checked your deployment logs, <pau"
    clause, tail = extract_first_clause(buf)
    assert clause is None
    assert tail == buf


def test_extract_first_clause_forces_split_at_max_words_without_punctuation() -> None:
    buf = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen"
    clause, tail = extract_first_clause(buf, min_words=5, max_words=10)
    assert clause == "one two three four five six seven eight nine ten"
    assert tail == "eleven twelve thirteen fourteen fifteen"


def test_prosody_translator_maps_elevenlabs_v3_and_strips_v25() -> None:
    src = "<whisper>Keep this quiet</whisper> <sigh> <excited>we just shipped it!</excited>"
    v3 = render_for_elevenlabs(src, supports_dialogue_tags=True)
    v25 = render_for_elevenlabs(src, supports_dialogue_tags=False)
    assert "[whispers]" in v3
    assert "[sighs]" in v3
    assert "[excited]" in v3
    assert "[" not in v25 and "<" not in v25
    assert "Keep this quiet" in v25 and "we just shipped it!" in v25


def test_prosody_translator_maps_fishaudio_native_cues() -> None:
    src = "<warm>Good morning</warm> <chuckle> <pause=200ms> <excited>ready to roll!</excited>"
    rendered = render_for_fishaudio(src)
    assert "(soft tone)" in rendered
    assert "(chuckling)" in rendered
    assert "(excited)" in rendered
    assert "<" not in rendered


def test_prosody_translator_maps_kokoro_blend_speed_and_pauses() -> None:
    src = "<whisper>Hey there</whisper> <pause=180ms> <excited>big news today!</excited>"
    segments = render_for_kokoro(src, base_voice="af_heart", base_speed=1.0)
    assert len(segments) == 2
    assert segments[0].text == "Hey there"
    assert segments[0].blend_voice == "af_nicole"
    assert 0.15 <= segments[0].blend_weight <= 0.30
    assert segments[0].speed < 1.0
    assert segments[0].pause_after_ms == 180
    assert segments[1].text == "big news today!"
    assert segments[1].blend_voice == "af_sky"
    assert segments[1].speed > 1.0


def test_clean_text_for_tts_preserves_allowlisted_tags_only_when_opted_in() -> None:
    raw = "<warm>Hello there</warm> <script>bad</script> <pause=150ms> world."
    plain = clean_text_for_tts(raw, spoken_prose=True)
    preserved = clean_text_for_tts(raw, spoken_prose=True, preserve_prosody_tags=True)
    assert not has_prosody_tags(plain)
    assert "<script>" not in plain and "<script>" not in preserved
    assert "<warm>" in preserved and "<pause=150ms>" in preserved
    assert strip_prosody_tags(preserved) == "Hello there bad world."


def test_kokoro_style_vector_blending_and_fallback() -> None:
    class _FakeEngine:
        def __init__(self):
            self.voices = {
                "af_heart": {5: np.full((1, 256), 1.0, dtype=np.float32)},
                "af_sky": {5: np.full((1, 256), 3.0, dtype=np.float32)},
            }

        def get_voice_style(self, voice: str):
            return self.voices[voice]

    eng = _FakeEngine()
    blended = _resolve_style_vector(eng, "af_heart", 5, ("af_sky", 0.25))
    assert np.allclose(blended, 1.5)
    fallback = _resolve_style_vector(eng, "af_heart", 5, ("missing_voice", 0.25))
    assert np.allclose(fallback, 1.0)


def test_apply_fade_out_pcm_ramps_tail_to_zero() -> None:
    pcm = np.full(2400, 10000, dtype="<i2").tobytes()
    faded = apply_fade_out_pcm(pcm, sample_rate=24000, fade_ms=25)
    assert len(faded) == len(pcm)
    out = np.frombuffer(faded, dtype="<i2")
    assert out[0] == 10000
    assert abs(int(out[-1])) <= 1


def test_mixin_clause_first_then_sentence_mode_and_cutoff_tracking() -> None:
    class _DummyTTS(TTSPipelineMixin):
        def __init__(self):
            self._init_tts_pipeline_state()

        def _extract_complete_sentences(self, text: str):
            from distr.core.agent.services.tts.sentence_split import extract_complete_sentences

            return extract_complete_sentences(text)

    tts = _DummyTTS()
    chunks1, tail1 = tts.extract_streaming_chunks("I checked the logs right away, and everything looks")
    assert chunks1 == ["I checked the logs right away,"]
    assert tail1 == "and everything looks"

    # After chunk 1 is flushed, subsequent chunks wait for full sentence boundaries.
    chunks2, tail2 = tts.extract_streaming_chunks(tail1 + " green, with zero errors")
    assert chunks2 == []
    assert "zero errors" in tail2

    tts.record_spoken_chunk("I checked the logs right away,")
    tts.record_spoken_chunk("and everything looks green.")
    assert tts.last_spoken_cutoff() == "I checked the logs right away, and everything looks green."


def test_voice_turn_prepare_api_messages_windows_large_history_and_adds_prosody_hint() -> None:
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    svc = object.__new__(OpenAICompatibleLLMService)
    svc._speaker_enabled = True
    svc._is_telegram_request = False
    svc._model_name = "deepseek/deepseek-v4.1-flash-1214"
    svc._pending_domain_tool_hints = ""
    svc._get_provider_name = lambda: "openrouter"
    svc._validate_messages = lambda msgs: msgs
    svc._messages = [{"role": "system", "content": "You are a helpful assistant."}]
    for idx in range(200):
        svc._messages.append({"role": "user", "content": f"Message {idx}"})
        svc._messages.append({"role": "assistant", "content": f"Reply {idx}"})

    prepared = svc._prepare_api_messages()
    assert len(prepared) <= 32
    assert prepared[0]["role"] == "system"
    assert "Message 199" in str(prepared[-2]["content"])
    assert any("Voice delivery:" in str(m.get("content", "")) for m in prepared)


def test_refresh_system_prompt_caches_per_chat_id() -> None:
    import asyncio
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    svc = object.__new__(OpenAICompatibleLLMService)
    svc._messages = []
    calls: list[int] = []
    active = {"chat_id": 10}

    class _FakeChatMgr:
        def get_current_chat(self):
            return active["chat_id"]

    svc.chat_manager = _FakeChatMgr()

    def _build_system_message(chat_id=None, include_tools_description=False):
        calls.append(chat_id)
        return {"role": "system", "content": f"Prompt for {chat_id}"}

    svc._build_system_message = _build_system_message

    async def _run():
        await svc._refresh_system_prompt_for_generation()
        await svc._refresh_system_prompt_for_generation()
        active["chat_id"] = 20
        await svc._refresh_system_prompt_for_generation()

    asyncio.run(_run())
    assert calls == [10, 20]
    assert svc._messages[0]["content"] == "Prompt for 20"


def test_openrouter_disables_reasoning_on_voice_turns_only() -> None:
    from distr.core.agent.services.llm.providers.openrouter import OpenRouterLLMService

    svc = object.__new__(OpenRouterLLMService)
    svc._openrouter_max_tokens = lambda: 2048
    svc._speaker_enabled = True
    svc._is_telegram_request = False
    voice_kwargs = svc._chat_completion_compatibility_kwargs(None)
    assert voice_kwargs["extra_body"].get("reasoning") == {"enabled": False}

    svc._speaker_enabled = False
    text_kwargs = svc._chat_completion_compatibility_kwargs(None)
    assert "reasoning" not in text_kwargs["extra_body"]


def test_system_wide_humor_and_prosody_directives_present() -> None:
    from pathlib import Path
    from distr.core.agent.constants import DEFAULT_PERSONA
    from distr.core.agent.services.llm.voice_turn_policy import voice_prosody_instruction

    root = Path(__file__).resolve().parents[2]
    full_prompt = (root / "distr/core/agent/services/llm/system_prompt.txt").read_text(encoding="utf-8").lower()
    lite_prompt = (root / "distr/core/agent/services/llm/system_prompt_lite.txt").read_text(encoding="utf-8").lower()
    persona = DEFAULT_PERSONA.lower()
    prosody = voice_prosody_instruction().lower()

    for text in (full_prompt, lite_prompt, persona):
        assert "dark" in text and "humor" in text
        assert "greeting" in text or "greetings" in text

    assert "<laugh>" in prosody
    assert "<chuckle>" in prosody
    assert "<whisper>" in prosody
    assert "<excited>" in prosody


def test_anthropic_kv_compiler_injects_voice_prosody_into_turn_context() -> None:
    from distr.core.agent.services.llm.kv_prompt_compiler import compile_anthropic_turn_for_kv_cache
    from distr.core.agent.services.llm.voice_turn_policy import voice_prosody_instruction

    hint = voice_prosody_instruction()
    cached_system, compiled_msgs, _, static_prefix = compile_anthropic_turn_for_kv_cache(
        {"role": "system", "static_prefix": "Base prompt.", "dynamic_suffix": ""},
        [{"role": "user", "content": "Hey there"}],
        None,
        brevity_instruction=hint,
        cache_control={"type": "ephemeral"},
        inject_turn_context=True,
    )
    assert static_prefix == "Base prompt."
    assert "Voice delivery:" not in str(cached_system)
    assert "Voice delivery:" in str(compiled_msgs[-1]["content"])
