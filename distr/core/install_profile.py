"""Translate the terminal setup selections into the app's existing settings."""

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class InstallProfile:
    chat_provider: str
    chat_model: str
    stt_provider: str = ""
    stt_model: str = ""
    tts_provider: str = ""
    tts_model: str = ""
    voice: str = ""
    input_device: str = "System Default"
    output_device: str = "System Default"
    download_ollama: bool = False
    trial_mode: bool = False
    ui_language: str = ""

    def settings(self, keys: Mapping[str, str]) -> dict[str, str | bool]:
        result: dict[str, str | bool] = {
            "input_device": self.input_device,
            "output_device": self.output_device,
            "play_output": self.output_device,
            "chat_voice_enabled": bool(self.tts_provider),
        }
        if self.ui_language:
            from distr.core.i18n import SUPPORTED_LANGUAGES

            lang = self.ui_language.strip().lower()
            if lang in SUPPORTED_LANGUAGES:
                result["ui_language"] = lang
        if self.chat_provider:
            for prefix in ("conversational_llm", "llm", "agent"):
                result[f"{prefix}_provider"] = self.chat_provider
                result[f"{prefix}_model"] = self.chat_model
        if self.stt_provider:
            transcription_labels = {
                "whisper": "Whisper.cpp (Local & Offline)",
                "vosk": "Vosk (Offline)",
                "parakeet": "Parakeet v3 (Local ONNX)",
                "parakeet:v3": "Parakeet v3 (Local ONNX)",
                "canary": "Canary 180M Flash (Local ONNX)",
                "canary:180m-flash": "Canary 180M Flash (Local ONNX)",
                "whisper_onnx_small": "Whisper Small (Local ONNX)",
                "whisper:small": "Whisper Small (Local ONNX)",
                "whisper_onnx_turbo": "Whisper Turbo (Local ONNX)",
                "whisper:turbo": "Whisper Turbo (Local ONNX)",
                "assemblyai": f"AssemblyAI ({self.stt_model})",
                "openai": f"OpenAI ({self.stt_model})",
            }
            transcription = transcription_labels[self.stt_provider]
            result.update(transcription_model=transcription, input_speech=transcription)
        else:
            result.update(transcription_model="Disabled", input_speech="Disabled")
        if self.tts_provider:
            from distr.core.agent.constants import TTS_ELEVENLABS, TTS_KOKORO, TTS_OPENAI
            from distr.core.agent.services.tts.fishaudio_config import DEFAULT_FISHAUDIO_AGENT

            display_name = {
                "openai": TTS_OPENAI,
                "elevenlabs": TTS_ELEVENLABS,
                "fishaudio": DEFAULT_FISHAUDIO_AGENT,
                "kokoro": TTS_KOKORO,
            }[self.tts_provider]
            result.update(
                tts_provider=display_name,
                voice_provider=self.tts_provider,
                tts_voice=self.voice,
            )
            if self.tts_provider in ("openai", "elevenlabs", "fishaudio"):
                result[f"{self.tts_provider}_tts_model"] = self.tts_model
            result[f"{self.tts_provider}_voice"] = self.voice

        if self.trial_mode:
            result["trial_mode"] = True
            trial_token = keys.get("trial", "")
            if trial_token:
                result["openrouter_key"] = trial_token
                result["openrouter_enabled"] = True
                result["fishaudio_key"] = trial_token
                result["fishaudio_enabled"] = True
                if self.stt_provider == "openai":
                    result["openai_key"] = trial_token
                    result["openai_enabled"] = True

        providers = {self.chat_provider, self.stt_provider, self.tts_provider}
        for vendor in ("openai", "openrouter", "assemblyai", "elevenlabs", "fishaudio", "anthropic", "groq"):
            if vendor in providers and keys.get(vendor):
                result[f"{vendor}_key"] = keys[vendor]
                result[f"{vendor}_enabled"] = True
        return result
