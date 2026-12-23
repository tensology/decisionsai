from distr.core.agent.services.llm.core_mixin import LLMSharedMixin
from distr.core.agent.tools.media.save_audio import (
    SaveAudioTool,
    generate_export_chunk,
    split_export_text,
)


class _DummyLlm(LLMSharedMixin):
    def __init__(self) -> None:
        self._model_name = "test-model"
        self.chat_manager = None
        self.event_queue = None
        self.command_queue = None
        self.confirmation_results_dict = None
        self._tools = []
        self._tools_dict = {}

    def _wire_request_tool_callback(self) -> None:
        pass


def test_long_export_text_is_split_at_natural_boundaries() -> None:
    text = "First sentence. " + ("long words " * 120) + "Final sentence."
    chunks = split_export_text(text, max_chars=160)

    assert len(chunks) > 2
    assert all(0 < len(chunk) <= 160 for chunk in chunks)
    assert " ".join(chunks).replace("  ", " ") == text.strip().replace("  ", " ")


def test_export_chunk_retries_a_transient_provider_failure(monkeypatch, tmp_path) -> None:
    generated_wav = tmp_path / "generated.wav"
    generated_wav.write_bytes(b"wav")
    attempts = []

    def _generate(text, provider, voice, speed):
        attempts.append((text, provider, voice, speed))
        if len(attempts) == 1:
            raise RuntimeError("temporary provider error")
        return str(generated_wav)

    monkeypatch.setattr("distr.core.audio.tts_handler.generate_tts_audio", _generate)
    monkeypatch.setattr(
        "distr.core.agent.tools.media.save_audio.time.sleep",
        lambda _: None,
    )

    result = generate_export_chunk(
        "Narration chunk",
        provider="pixazo",
        voice="custom_14",
    )

    assert result == str(generated_wav)
    assert len(attempts) == 2


def test_set_tts_service_refreshes_warmed_save_audio_tool(monkeypatch) -> None:
    from distr.core.agent.tools import loader

    save_audio = SaveAudioTool(tts_service=None)
    speech_service = object()
    monkeypatch.setattr(loader, "_tool_cache", {"save_audio": save_audio})
    monkeypatch.setattr(loader, "get_warmed_tools_list", lambda: [save_audio])

    llm = _DummyLlm()
    llm.set_tts_service(speech_service)

    assert save_audio._tts_service is speech_service
    assert llm._tools_dict["save_audio"] is save_audio


def test_save_audio_honours_mp3_and_downloads(monkeypatch, tmp_path) -> None:
    from distr.core.agent.tools.media import save_audio as save_audio_module

    class _FakeSpeechService:
        _provider_id = "pixazo"
        voice_id = "custom_7"

    generated = []
    converted = []
    source_wav = tmp_path / "generated.wav"
    source_wav.write_bytes(b"wav")
    monkeypatch.setattr(save_audio_module, "get_clipboard_content", lambda: "Clipboard narration")
    monkeypatch.setattr(save_audio_module, "get_output_path", lambda destination: str(tmp_path))

    def _generate(text, provider, voice, speed):
        generated.append((text, provider, voice, speed))
        return str(source_wav)

    def _convert(wav_path, mp3_path):
        converted.append((wav_path, mp3_path))
        from pathlib import Path

        Path(mp3_path).write_bytes(b"mp3")
        return mp3_path

    monkeypatch.setattr("distr.core.audio.tts_handler.generate_tts_audio", _generate)
    monkeypatch.setattr("distr.core.audio.tts_handler.wav_to_mp3", _convert)

    tool = SaveAudioTool(tts_service=_FakeSpeechService())
    result = tool._run(
        text="Save the clipboard as audio",
        audio_format="mp3",
        destination="downloads",
    )

    assert "Successfully saved audio" in result
    assert result.endswith(".mp3")
    assert generated == [("Clipboard narration", "pixazo", "custom_7", 1.0)]
    assert len(converted) == 1


def test_save_audio_accepts_explicit_content_without_command_words(monkeypatch, tmp_path) -> None:
    from distr.core.agent.tools.media import save_audio as save_audio_module

    generated = []
    source_wav = tmp_path / "generated.wav"
    source_wav.write_bytes(b"wav")
    monkeypatch.setattr(
        save_audio_module,
        "get_clipboard_content",
        lambda: (_ for _ in ()).throw(AssertionError("clipboard must not be read when content is given")),
    )
    monkeypatch.setattr(save_audio_module, "get_output_path", lambda destination: str(tmp_path))

    def _generate(text, provider, voice, speed):
        generated.append((text, provider, voice, speed))
        return str(source_wav)

    monkeypatch.setattr("distr.core.audio.tts_handler.generate_tts_audio", _generate)
    monkeypatch.setattr(
        "distr.core.audio.tts_handler.wav_to_mp3",
        lambda wav_path, mp3_path: open(mp3_path, "wb").write(b"mp3") and mp3_path,
    )

    tool = SaveAudioTool(tts_service=None)
    monkeypatch.setattr(save_audio_module, "_selected_chat_voice", lambda chat_id: (None, None))
    result = tool._run(
        text="create an audio file on my desktop that has this in it",
        content="The message that should be spoken.",
        destination="desktop",
    )

    assert "Successfully saved audio" in result
    assert result.endswith(".mp3")
    assert generated == [("The message that should be spoken.", None, None, 1.0)]


def test_save_audio_uses_selected_chat_voice_and_normalizes_every_provider(monkeypatch, tmp_path) -> None:
    from distr.core.agent.tools.media import save_audio as save_audio_module

    class _Manager:
        def get_current_chat(self):
            return 3426

    class _StaleSpeechService:
        _provider_id = "coqui"
        voice_id = "p225"

    generated = []
    source_wav = tmp_path / "generated.wav"
    source_wav.write_bytes(b"wav")
    monkeypatch.setattr(save_audio_module, "get_output_path", lambda destination: str(tmp_path))
    monkeypatch.setattr(
        save_audio_module,
        "_selected_chat_voice",
        lambda chat_id: ("Fish Audio (Online)", "8cb180b1ab9949e2bb59e1aaf9fa062c"),
    )

    def _generate(text, provider, voice, speed):
        generated.append((text, provider, voice, speed))
        return str(source_wav)

    monkeypatch.setattr("distr.core.audio.tts_handler.generate_tts_audio", _generate)
    monkeypatch.setattr(
        "distr.core.audio.tts_handler.wav_to_mp3",
        lambda wav_path, mp3_path: open(mp3_path, "wb").write(b"mp3") and mp3_path,
    )

    tool = SaveAudioTool(tts_service=_StaleSpeechService(), chat_manager=_Manager())
    result = tool._run(content="Narration", destination="downloads")

    assert "Successfully saved audio" in result
    assert generated == [("Narration", "fishaudio", "8cb180b1ab9949e2bb59e1aaf9fa062c", 1.0)]


def test_save_audio_resolves_fishaudio_service_without_provider_id(monkeypatch, tmp_path) -> None:
    from distr.core.agent.tools.media import save_audio as save_audio_module

    class _FishSpeechService:
        voice_id = "8cb180b1ab9949e2bb59e1aaf9fa062c"

    _FishSpeechService.__module__ = "distr.core.agent.services.tts.fishaudio"

    generated = []
    source_wav = tmp_path / "generated.wav"
    source_wav.write_bytes(b"wav")
    monkeypatch.setattr(save_audio_module, "get_output_path", lambda destination: str(tmp_path))
    monkeypatch.setattr(save_audio_module, "_selected_chat_voice", lambda chat_id: (None, None))

    def _generate(text, provider, voice, speed):
        generated.append((text, provider, voice, speed))
        return str(source_wav)

    monkeypatch.setattr("distr.core.audio.tts_handler.generate_tts_audio", _generate)
    monkeypatch.setattr(
        "distr.core.audio.tts_handler.wav_to_mp3",
        lambda wav_path, mp3_path: open(mp3_path, "wb").write(b"mp3") and mp3_path,
    )

    tool = SaveAudioTool(tts_service=_FishSpeechService())
    tool._run(content="Narration", destination="downloads")

    assert generated[0][1] == "fishaudio"
