"""
OpenAI Speech API TTS — retired online provider.

OpenAI shut off legacy Speech API TTS models (tts-1, tts-1-hd, gpt-4o-mini-tts).
Descriptor kept so legacy saved settings/chat values still normalize to ``openai``.
"""

from distr.core.agent.services.tts.retired_tts_descriptor import RetiredTTSProviderDescriptor

DEFAULT_OPENAI_VOICE = "alloy"
DEFAULT_OPENAI_AGENT = "Alloy"


class OpenAIDescriptor(RetiredTTSProviderDescriptor):
    provider_id = "openai"
    display_name = "OpenAI (Online)"
    provider_type = "online"
    settings_key_name = "openai_voice"
    default_voice_id = DEFAULT_OPENAI_VOICE
    output_sample_rate = 24000
    agent_display_name = DEFAULT_OPENAI_AGENT
    name_match_tokens = ("openai",)
    playback_speed_bounds = (0.25, 4.0)

    def _retired_error(self) -> RuntimeError:
        return RuntimeError(
            "OpenAI shut off legacy TTS models (tts-1, tts-1-hd, gpt-4o-mini-tts) on "
            "January 6, 2027. OpenAI TTS is retired; choose Fish Audio, ElevenLabs, "
            "Kokoro, Coqui, or Supertonic in Settings -> General."
        )


DESCRIPTOR = OpenAIDescriptor()
